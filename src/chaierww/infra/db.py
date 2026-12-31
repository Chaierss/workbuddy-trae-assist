from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 13
#: 迁移前备份保留份数（按文件名时间排序滚动）。
KEEP_PRE_MIGRATE = 5


class DatabaseIntegrityError(RuntimeError):
    """数据库完整性检查失败，或迁移前后结果不可信。

    消息里带路径与可恢复来源提示，直接显示给用户也不会误导。
    """


def now_iso() -> str:
    """统一用 UTC ISO8601 存时间，展示层再做本地化，避免时区混用。"""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False：FastAPI 的同步端点在线程池里执行，连接必须可跨线程使用。
    # 并发安全由仓储层的串行化锁保证（事务边界不能交错），不能只靠 SQLite 自身。
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # 多个服务共用同一连接时，写锁竞争应当等待而不是立刻报错。
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


_SCHEMA_V1 = """
CREATE TABLE accounts (
    id               TEXT PRIMARY KEY,
    scope            TEXT NOT NULL,
    external_id      TEXT NOT NULL,
    display_name     TEXT NOT NULL,
    note             TEXT NOT NULL DEFAULT '',
    avatar_path      TEXT,
    source           TEXT NOT NULL DEFAULT 'local_import',
    credential_state TEXT NOT NULL DEFAULT 'unverified',
    last_used_at     TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    deleted_at       TEXT,
    UNIQUE (scope, external_id)
);

CREATE INDEX idx_accounts_scope ON accounts (scope, deleted_at);

CREATE TABLE credentials (
    id         TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    sealed     BLOB NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    is_current INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX idx_credentials_account ON credentials (account_id, created_at DESC);

CREATE TABLE snapshots (
    id            TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    reason        TEXT NOT NULL,
    account_id    TEXT,
    directory     TEXT NOT NULL,
    total_bytes   INTEGER NOT NULL DEFAULT 0,
    file_count    INTEGER NOT NULL DEFAULT 0,
    verified      INTEGER NOT NULL DEFAULT 0,
    note          TEXT NOT NULL DEFAULT ''
);

CREATE INDEX idx_snapshots_scope ON snapshots (scope, created_at DESC);

CREATE TABLE switch_jobs (
    id                TEXT PRIMARY KEY,
    scope             TEXT NOT NULL,
    source_account_id TEXT,
    target_account_id TEXT NOT NULL,
    snapshot_id       TEXT,
    state             TEXT NOT NULL,
    dry_run           INTEGER NOT NULL DEFAULT 0,
    failed_step       TEXT,
    error             TEXT,
    started_at        TEXT NOT NULL,
    finished_at       TEXT
);

CREATE INDEX idx_switch_jobs_scope ON switch_jobs (scope, started_at DESC);
"""


def _migrate_v1(conn: sqlite3.Connection) -> None:
    # executescript 会先提交已开启的事务，因此这里把 BEGIN/COMMIT 写进脚本本身，
    # 保证建表要么全成、要么全不成。
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V1 + "\nCOMMIT;")


#: v2：凭据探测记录（过期时间未知时的盲续期节流）+ 活动执行流水。
#: 两张表都只追加，不参与任何账号状态判定以外的读放大。
_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS credential_probes (
    account_id TEXT PRIMARY KEY REFERENCES accounts (id) ON DELETE CASCADE,
    probed_at  TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS activity_runs (
    id           TEXT PRIMARY KEY,
    account_id   TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    activity_key TEXT NOT NULL,
    day          TEXT NOT NULL,
    attempt      INTEGER NOT NULL DEFAULT 1,
    status       TEXT NOT NULL,
    message      TEXT NOT NULL DEFAULT '',
    reward       REAL,
    at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_activity_runs_day ON activity_runs (day, account_id);
CREATE INDEX IF NOT EXISTS idx_activity_runs_account ON activity_runs (account_id, at DESC);
"""


def _migrate_v2(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V2 + "\nCOMMIT;")


#: v3：凭据探测的连续认证失败次数。连续 3 次 401/403 后停止自动续期，
#: 避免对已确认失效的号反复打上游（重新扫码登录后计数清零）。
_SCHEMA_V3 = """
ALTER TABLE credential_probes ADD COLUMN failures INTEGER NOT NULL DEFAULT 0;
"""


def _migrate_v3(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V3 + "\nCOMMIT;")


#: v4：多账号会话同步。
#:
#: - ``accounts.credential_generation``：登录态代际。每次回写/续期 +1，
#:   网页版快照与会话镜像都记录自己看到的代际，跨代不做覆盖（宁可让用户重登）。
#: - ``sync_state``：每个账号的同步状态与水印（按 ``account_id`` 唯一）。
#: - ``sync_items``：一条会话血统（``stable_key``）在某账号下的镜像与落地 cid。
#: - ``sync_jobs``：同步执行流水，只追加。
_SCHEMA_V4 = """
ALTER TABLE accounts ADD COLUMN credential_generation INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS sync_state (
    account_id            TEXT PRIMARY KEY REFERENCES accounts (id) ON DELETE CASCADE,
    scope                 TEXT NOT NULL,
    external_id           TEXT NOT NULL,
    enabled               INTEGER NOT NULL DEFAULT 1,
    state                 TEXT NOT NULL DEFAULT 'idle',
    credential_generation INTEGER NOT NULL DEFAULT 0,
    last_captured_at      TEXT,
    last_applied_at       TEXT,
    items_total           INTEGER NOT NULL DEFAULT 0,
    items_pending         INTEGER NOT NULL DEFAULT 0,
    last_error            TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_sync_state_scope ON sync_state (scope, state);

CREATE TABLE IF NOT EXISTS sync_items (
    account_id        TEXT NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
    stable_key        TEXT NOT NULL,
    local_cid         TEXT,
    workspace         TEXT NOT NULL DEFAULT '',
    title             TEXT NOT NULL DEFAULT '',
    content_sha256    TEXT NOT NULL,
    content_bytes     INTEGER NOT NULL DEFAULT 0,
    content_lines     INTEGER NOT NULL DEFAULT 0,
    meta_json         TEXT NOT NULL DEFAULT '',
    source_updated_at TEXT,
    captured_at       TEXT NOT NULL,
    applied_at        TEXT,
    deleted_at        TEXT,
    conflict_of       TEXT,
    conflict_sha256   TEXT,
    PRIMARY KEY (account_id, stable_key)
);

CREATE INDEX IF NOT EXISTS idx_sync_items_pending
    ON sync_items (account_id, applied_at, deleted_at);

CREATE TABLE IF NOT EXISTS sync_jobs (
    id            TEXT PRIMARY KEY,
    scope         TEXT NOT NULL,
    account_id    TEXT NOT NULL,
    direction     TEXT NOT NULL,
    state         TEXT NOT NULL,
    items_total   INTEGER NOT NULL DEFAULT 0,
    items_changed INTEGER NOT NULL DEFAULT 0,
    failed_step   TEXT,
    error         TEXT NOT NULL DEFAULT '',
    started_at    TEXT NOT NULL,
    finished_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_sync_jobs_account
    ON sync_jobs (account_id, started_at DESC);
"""


def _migrate_v4(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V4 + "\nCOMMIT;")


#: v5：账号分组。空串 = 未分组；不建独立表，分组就是账号上的一个自由文本标签。
_SCHEMA_V5 = """
ALTER TABLE accounts ADD COLUMN group_name TEXT NOT NULL DEFAULT '';
"""


def _migrate_v5(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V5 + "\nCOMMIT;")


#: v6：续期结果可审计。``detail`` 存上游原文，``last_code`` 存最近一次失败错误码，
#: ``last_refresh_at`` 只在续期成功时更新 —— 卡片据此区分「巡检过」与「续期过」。
_SCHEMA_V6 = """
ALTER TABLE credential_probes ADD COLUMN detail TEXT NOT NULL DEFAULT '';
ALTER TABLE credential_probes ADD COLUMN last_code TEXT NOT NULL DEFAULT '';
ALTER TABLE credential_probes ADD COLUMN last_refresh_at TEXT;
"""


def _migrate_v6(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V6 + "\nCOMMIT;")


#: v7：巡检历史与对账审计。汇总行仍只保留最后一次结论（供调度节流），
#: 历史表保存每号最近 20 条，据此还原「哪天失败、哪天恢复」的时间线。
#: ``next_retry_at`` 记录退避 / 熔断的下次可重试时间，供卡片直接展示。
_SCHEMA_V7 = """
ALTER TABLE credential_probes ADD COLUMN next_retry_at TEXT;
CREATE TABLE IF NOT EXISTS credential_probe_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    at TEXT NOT NULL,
    status TEXT NOT NULL,
    code TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    refreshed INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_probe_log_account
    ON credential_probe_log (account_id, seq DESC);
CREATE TABLE IF NOT EXISTS credential_reconcile (
    account_id TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    result TEXT NOT NULL
);
"""


def _migrate_v7(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V7 + "\nCOMMIT;")


#: v8：上游兼容雷达 + 登录健康 + 活动目录版本。
#:
#: - ``compat_snapshots``：只存结构指纹（键路径哈希）与版本号，**不存任何值**；
#: - ``accounts.login_state``：登录探测结论（unknown / valid / expiring / invalid /
#:   blocked），与凭据巡检结论分开，探测失败不改它；
#: - ``activity_runs.catalog_version``：这一行是用哪版活动目录跑出来的，
#:   目录升级后页面据此提示「上游目录可能变了」。
_SCHEMA_V8 = """
CREATE TABLE IF NOT EXISTS compat_snapshots (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    platform         TEXT NOT NULL,
    scope            TEXT NOT NULL,
    client_version   TEXT NOT NULL DEFAULT '',
    fingerprint      TEXT NOT NULL,
    state_paths_ok   INTEGER NOT NULL DEFAULT 0,
    missing_paths    TEXT NOT NULL DEFAULT '[]',
    first_seen_at    TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    UNIQUE (platform, scope, fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_compat_recent
    ON compat_snapshots (platform, scope, last_seen_at DESC);

ALTER TABLE accounts ADD COLUMN login_state TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE accounts ADD COLUMN last_login_probe_at TEXT;
ALTER TABLE accounts ADD COLUMN login_probe_detail TEXT NOT NULL DEFAULT '';
ALTER TABLE activity_runs ADD COLUMN catalog_version TEXT NOT NULL DEFAULT '';
"""


def _migrate_v8(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V8 + "\nCOMMIT;")


#: v9：健康中心事件流。信号仍然实时读本地数据，这里只存「人怎么看这件事」：
#: 事件状态（待处理 / 已确认 / 稍后提醒 / 已解决）与处置审计。
#:
#: - ``health_events.dedupe_key`` 唯一：同一异常反复刷新只更新末次时间，不刷屏；
#: - 信号消失时自动置 ``resolved``，不要求用户手动关闭；
#: - ``health_actions`` 只追加，回答「谁在什么时候点了什么、结果如何」；
#: - ``compat_snapshots.confirmed_at``：结构指纹经人工确认后不再反复报「待确认」。
_SCHEMA_V9 = """
CREATE TABLE IF NOT EXISTS health_events (
    id               TEXT PRIMARY KEY,
    dedupe_key       TEXT NOT NULL UNIQUE,
    kind             TEXT NOT NULL,
    severity         TEXT NOT NULL,
    scope            TEXT NOT NULL DEFAULT '',
    account_id       TEXT,
    title            TEXT NOT NULL,
    detail           TEXT NOT NULL DEFAULT '',
    evidence         TEXT NOT NULL DEFAULT '{}',
    actions          TEXT NOT NULL DEFAULT '[]',
    state            TEXT NOT NULL DEFAULT 'open',
    first_seen_at    TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    state_changed_at TEXT,
    snoozed_until    TEXT,
    resolved_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_health_events_state
    ON health_events (state, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_health_events_account
    ON health_events (account_id, state);

CREATE TABLE IF NOT EXISTS health_actions (
    seq      INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    action   TEXT NOT NULL,
    ok       INTEGER NOT NULL,
    message  TEXT NOT NULL DEFAULT '',
    at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_health_actions_event
    ON health_actions (event_id, seq DESC);
"""


def _migrate_v9(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V9 + "\nCOMMIT;")
    # SQLite 没有 ADD COLUMN IF NOT EXISTS；先看列再看要不要加，
    # 避免迁移执行到一半中断、重跑时被「列已存在」卡住。
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(compat_snapshots)")}
    if "confirmed_at" not in columns:
        conn.execute("ALTER TABLE compat_snapshots ADD COLUMN confirmed_at TEXT")


#: v10：活动截止快照 + 网关自动隔离。
#:
#: - ``activity_snapshots``：检测结果的**最近一次**状态（不是流水），
#:   用于「快到期但还没做完」的聚合；不存 token、不存上游响应原文。
#: - ``account_isolation``：网关连续认证失败的处置台账。只影响网关候选，
#:   不影响切号 / 数据；``isolated_until`` 到点自动回归，``released_at`` 是人工解除。
_SCHEMA_V10 = """
CREATE TABLE IF NOT EXISTS activity_snapshots (
    account_id   TEXT NOT NULL,
    activity_key TEXT NOT NULL,
    state        TEXT NOT NULL,
    period_end   TEXT,
    detected_at  TEXT NOT NULL,
    PRIMARY KEY (account_id, activity_key)
);

CREATE INDEX IF NOT EXISTS idx_activity_snapshots_period
    ON activity_snapshots (activity_key, period_end);

CREATE TABLE IF NOT EXISTS account_isolation (
    account_id       TEXT PRIMARY KEY,
    reason           TEXT NOT NULL DEFAULT 'auth',
    failure_count    INTEGER NOT NULL DEFAULT 0,
    first_failure_at TEXT,
    last_failure_at  TEXT,
    isolated_until   TEXT,
    released_at      TEXT,
    updated_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_account_isolation_until
    ON account_isolation (isolated_until);
"""


def _migrate_v10(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V10 + "\nCOMMIT;")


#: v11：兼容雷达存下「结构键路径」本身（仍然只有键路径，没有任何值）。
#:
#: 只存指纹哈希回答不了「到底哪个字段变了」——事件里只能写「结构待确认」。
#: 存下排序后的键路径，就能和上一版做差集，给出「新增了哪些字段、移除了哪些」。
_SCHEMA_V11 = """
ALTER TABLE compat_snapshots ADD COLUMN paths TEXT NOT NULL DEFAULT '[]';
"""


def _migrate_v11(conn: sqlite3.Connection) -> None:
    # SQLite 的 ADD COLUMN 没有 IF NOT EXISTS：先查列，避免中断重跑时卡在「已存在」。
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(compat_snapshots)")}
    if "paths" not in columns:
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V11 + "\nCOMMIT;")


#: v12：活动流水记下「跳过 / 失败的原因分类」（done / upstream / prereq / detect / other）。
#:
#: 只靠 status 分不清两种 skipped：一种是「今天已经做完了」，另一种是「这次没做成、
#: 下一轮再看」。前者应当让当天的失败结论失效，后者不能 —— 所以把分类落库，
#: 由仓储的聚合查询一次判完，健康中心才不会把已经做完的活动一直报成失败。
_SCHEMA_V12 = """
ALTER TABLE activity_runs ADD COLUMN reason TEXT NOT NULL DEFAULT '';
"""


def _migrate_v12(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(activity_runs)")}
    if "reason" not in columns:
        conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V12 + "\nCOMMIT;")


#: v13：两台机器的号池归属（2.19.0）。
#:
#: 上游的 refreshToken 是一次性轮转的，两端各刷一次就互相作废（``invalid_grant``）。
#: 所以这一版**不共享令牌**，而是把号分开：一个号只归一台机器，另一端只有一张
#: 只读占位卡。机器之间只交换「名册」（谁拥有哪些号），不交换任何凭据。
#:
#: - ``accounts.sync_role``：``local``（归本机）/ ``hosted``（归对端，本机无凭据）；
#: - ``accounts.sync_origin``：名册来自哪台主机（对方指纹）；本机权威的号上非空
#:   = 对端名册也声明了它（冲突提示，不自动改写归属）；
#: - ``accounts.sync_seen_at``：最近一次在对端名册里看到它的时刻；
#: - ``remote_peers``：配对结果与单调序号（一条通道一行）；
#: - ``remote_outbox``：待推送队列（落盘，重启后续传，按 ``seq`` 幂等）；
#: - ``remote_log``：同步流水，只存账号标识与结果，不存任何令牌；
#: - ``remote_pair_codes``：一次性配对码（只存哈希）。
_SCHEMA_V13 = """
CREATE TABLE IF NOT EXISTS remote_peers (
    id           TEXT PRIMARY KEY,
    role         TEXT NOT NULL,
    base_url     TEXT NOT NULL DEFAULT '',
    fingerprint  TEXT NOT NULL DEFAULT '',
    key_sealed   BLOB NOT NULL,
    state        TEXT NOT NULL DEFAULT 'active',
    created_at   TEXT NOT NULL,
    last_seen_at TEXT,
    last_push_at TEXT,
    last_pull_at TEXT,
    seq_out      INTEGER NOT NULL DEFAULT 0,
    seq_in       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS remote_outbox (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    peer_id         TEXT NOT NULL,
    kind            TEXT NOT NULL,
    dedupe_key      TEXT NOT NULL DEFAULT '',
    sealed          BLOB NOT NULL,
    created_at      TEXT NOT NULL,
    sent_at         TEXT,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error      TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_remote_outbox_pending
    ON remote_outbox (peer_id, sent_at, next_attempt_at);

CREATE TABLE IF NOT EXISTS remote_log (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,
    direction TEXT NOT NULL,
    kind      TEXT NOT NULL,
    result    TEXT NOT NULL,
    detail    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS remote_pair_codes (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at    TEXT
);
"""


def _migrate_v13(conn: sqlite3.Connection) -> None:
    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA_V13 + "\nCOMMIT;")
    # 列级变更逐列判断：迁移中途被打断时重跑不会卡在「列已存在」。
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(accounts)")}
    additions = (
        ("sync_role", "TEXT NOT NULL DEFAULT 'local'"),
        ("sync_origin", "TEXT NOT NULL DEFAULT ''"),
        ("sync_seen_at", "TEXT"),
    )
    with transaction(conn):
        for name, decl in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE accounts ADD COLUMN {name} {decl}")
        # 开发期用过的中间值 ``follower`` 统一改成 ``hosted``：语义从「跟随令牌」
        # 变成「归对端」，值也一起改，免得两种含义混在同一个字段里。
        conn.execute("UPDATE accounts SET sync_role = 'hosted' WHERE sync_role = 'follower'")


def migrate(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version >= SCHEMA_VERSION:
        return version

    if version < 1:
        _migrate_v1(conn)
    if version < 2:
        _migrate_v2(conn)
    if version < 3:
        _migrate_v3(conn)
    if version < 4:
        _migrate_v4(conn)
    if version < 5:
        _migrate_v5(conn)
    if version < 6:
        _migrate_v6(conn)
    if version < 7:
        _migrate_v7(conn)
    if version < 8:
        _migrate_v8(conn)
    if version < 9:
        _migrate_v9(conn)
    if version < 10:
        _migrate_v10(conn)
    if version < 11:
        _migrate_v11(conn)
    if version < 12:
        _migrate_v12(conn)
    if version < 13:
        _migrate_v13(conn)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    return SCHEMA_VERSION


def open_database(path: Path, *, backup_dir: Path | None = None) -> sqlite3.Connection:
    """打开并迁移数据库；迁移前先留一份可校验备份。

    - 已有库先 ``PRAGMA quick_check``，坏库直接拒绝启动（带着恢复提示）；
    - 版本落后且给了 ``backup_dir`` 时，用 SQLite 在线备份写一份 ``v旧版本-时间.db``；
    - 迁移后再查一次，仍不通过则抛 ``DatabaseIntegrityError``。
    """
    existed = path.is_file() and path.stat().st_size > 0
    try:
        conn = connect(path)
    except sqlite3.DatabaseError as exc:
        raise DatabaseIntegrityError(
            f"启动时数据库无法打开：{path}（{exc}）。"
            "可从 backups/global/<id>/chaierww.db 恢复，或先移走该文件后重新启动。"
        ) from exc
    try:
        if existed:
            _require_integrity(conn, path, stage="启动")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if existed and 0 < version < SCHEMA_VERSION and backup_dir is not None:
            _backup_before_migrate(conn, backup_dir, version)
        migrate(conn)
        _require_integrity(conn, path, stage="迁移后")
    except BaseException:
        conn.close()
        raise
    return conn


def quick_check(conn: sqlite3.Connection) -> str:
    """``PRAGMA quick_check`` 的结果；``ok`` 表示可用。

    文件根本不是 SQLite 库时，PRAGMA 会抛 ``DatabaseError``；把它转成
    可读字符串，调用方统一按「不通过」处理。
    """
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
    except sqlite3.DatabaseError as exc:
        return f"error: {exc}"
    return str(row[0]) if row else "unknown"


def _require_integrity(conn: sqlite3.Connection, path: Path, *, stage: str) -> None:
    result = quick_check(conn)
    if result != "ok":
        raise DatabaseIntegrityError(
            f"{stage}时数据库完整性检查未通过：{path}（{result}）。"
            "可从 backups/global/<id>/chaierww.db 恢复，或先移走该文件后重新启动。"
        )


def _backup_before_migrate(
    conn: sqlite3.Connection, backup_dir: Path, version: int
) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"v{version}-{stamp}.db"
    dest = sqlite3.connect(str(target))
    try:
        conn.backup(dest)
    finally:
        dest.close()
    _prune_pre_migrate(backup_dir)


def _prune_pre_migrate(backup_dir: Path) -> None:
    files = sorted(backup_dir.glob("v*.db"))
    for stale in files[:-KEEP_PRE_MIGRATE]:
        # 备份清理失败不影响启动；留到下次再删。
        with suppress(OSError):
            stale.unlink()


def checkpoint(conn: sqlite3.Connection) -> None:
    """关闭前把 WAL 合并回主库；异常退出后的 ``-wal`` 残留靠这一步回收。"""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
