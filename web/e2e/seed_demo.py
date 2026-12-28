"""给 E2E 铺一份最小演示数据：一条「需重登」的号 + 一条今日失败的活动流水。

只写测试目录（CHAIERWW_HOME，默认仓库下的 .tmp-e2e），不碰真实数据；
脚本幂等，重复执行不会叠出重复账号或重复流水。
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from chaierww.domain.accounts.models import CredentialState  # noqa: E402
from chaierww.domain.accounts.repository import AccountRepository  # noqa: E402
from chaierww.infra.db import open_database  # noqa: E402
from chaierww.infra.secrets import default_box  # noqa: E402


def main() -> int:
    home = Path(os.environ.get("CHAIERWW_HOME") or ROOT / ".tmp-e2e")
    home.mkdir(parents=True, exist_ok=True)
    conn = open_database(home / "chaierww.db")
    repository = AccountRepository(conn, default_box())

    result = repository.upsert(
        scope="workbuddy-cn",
        external_id="e2e-abnormal",
        display_name="E2E 演示号",
        credential={"access_token": "e2e-token"},
        source="e2e",
    )
    account = result.account
    # 需要人工的那一类：异常分型条与批量动作都靠它出现。
    repository.set_credential_state(account.id, CredentialState.RELOGIN_REQUIRED)

    day = datetime.now(UTC).astimezone().date().isoformat()
    existing = conn.execute(
        "SELECT COUNT(*) AS count FROM activity_runs WHERE account_id = ? AND day = ?",
        (account.id, day),
    ).fetchone()
    if not int(existing["count"] or 0):
        repository.record_activity_runs(
            [
                {
                    "accountId": account.id,
                    "key": "workbuddy.daily_checkin",
                    "day": day,
                    "attempt": 1,
                    "status": "failed",
                    "message": "E2E 演示：上游 502",
                    "reward": None,
                }
            ]
        )
    print(account.id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
