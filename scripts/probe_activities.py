"""活动覆盖探测：用本机一个账号只读跑一次检测，把报告写进 docs。

用法：
    python scripts/probe_activities.py                # 号池里第一个可探测账号
    python scripts/probe_activities.py --account <id> # 指定账号
    python scripts/probe_activities.py --stdout       # 只打印，不落文件

只读：不代做活动、不改凭据、不写数据库。报告回答两件事——上游还有哪些条目
我们没代做（目录外），以及哪些条目本来就只能手动（附客户端深链与手动步骤）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from chaierww.domain.activities import coverage_report  # noqa: E402
from chaierww.domain.scopes import all_scopes  # noqa: E402
from chaierww.main import create_app  # noqa: E402

TARGET = ROOT / "docs" / "ACTIVITY-COVERAGE.md"


def _render(report: dict[str, Any]) -> str:
    """把探测结果渲染成 Markdown：人读的是结论，机器读的是表格。"""
    lines: list[str] = [
        "# 活动覆盖探测报告",
        "",
        "> 本文件由 `python scripts/probe_activities.py` 生成，只读探测、不代做活动。",
        "> 目录内「未检测到」不等于活动下线：上游对不同账号的返回本来就不一致。",
        "",
        f"- 生成时间：{report['generatedAt']}",
        f"- 目录版本：{report['catalogVersion']}",
        f"- 探测账号：{len(report['accounts'])} 个",
        "",
        "## 探测了谁",
        "",
        "| 账号 | 平台 | 可探测 | 条目数 | 说明 |",
        "|:--|:--|:--|--:|:--|",
    ]
    for account in report["accounts"]:
        lines.append(
            f"| {account['displayName']} | {account['platform']} | "
            f"{'是' if account['detectable'] else '否'} | {account['items']} | "
            f"{account['error'] or ''} |"
        )

    lines += [
        "",
        "## 目录外条目（检测到但没代做）",
        "",
    ]
    if report["uncatalogued"]:
        lines += [
            "| key | 平台 | 标题 | 分组 | 可否自动化 | 命中账号 |",
            "|:--|:--|:--|:--|:--|--:|",
        ]
        for row in report["uncatalogued"]:
            lines.append(
                f"| `{row['key']}` | {row['platform']} | {row['title']} | "
                f"{row['group']} | {'可' if row['automatable'] else '需手动'} | "
                f"{row['accounts']} |"
            )
    else:
        lines.append("本次探测没有发现目录外条目。")

    lines += ["", "## 只能手动做的条目（界面写明怎么做）", ""]
    if report["manual"]:
        for row in report["manual"]:
            lines.append(f"### {row['title']}（`{row['key']}`，{row['platform']}）")
            lines.append("")
            if row["reason"]:
                lines.append(f"- 为什么不能代做：{row['reason']}")
            if row["jumpUrl"]:
                lines.append(f"- 客户端入口：{row['jumpUrl']}")
            for task in row["tasks"]:
                title = task.get("title") or task.get("key") or ""
                detail = task.get("description") or task.get("note") or ""
                jump = task.get("jumpUrl") or ""
                line = f"- 待办：{title}"
                if detail:
                    line += f"（{detail}）"
                if jump:
                    line += f" → {jump}"
                lines.append(line)
            lines.append("")
    else:
        lines.append("本次探测没有发现只能手动做的条目。")

    lines += [
        "",
        "## 目录内条目",
        "",
        "| key | 平台 | 标题 | 代做 | 本次命中 |",
        "|:--|:--|:--|:--|--:|",
    ]
    for row in report["catalog"]:
        lines.append(
            f"| `{row['key']}` | {row['platform']} | {row['title']} | "
            f"{'自动' if row['automatable'] else '手动'} | {row['detected']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="活动覆盖探测（只读）")
    parser.add_argument("--account", help="只探测这个账号 id（默认号池第一个可探测账号）")
    parser.add_argument("--stdout", action="store_true", help="只打印，不写 docs")
    args = parser.parse_args(argv)

    app = create_app()
    service = app.state.accounts
    implemented = [scope.key for scope in all_scopes() if scope.implemented]
    accounts = service.list_merged(implemented)
    if args.account:
        accounts = [item for item in accounts if item.id == args.account]
    if not accounts:
        print("[SKIP] 号池里没有可探测的账号：先在应用里加一个号再跑。", file=sys.stderr)
        return 2

    detected = app.state.activities.detect(accounts[:1], force=True)
    report = coverage_report(detected)
    markdown = _render(report)

    if args.stdout:
        print(markdown)
        return 0

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(markdown, encoding="utf-8")
    print(f"[OK] 报告已写入 {TARGET.relative_to(ROOT)}")
    if report["uncatalogued"]:
        print(f"     目录外条目 {len(report['uncatalogued'])} 项，见报告第二节")
    else:
        print("     没有发现目录外条目")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
