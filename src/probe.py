#!/usr/bin/env python3
"""定时任务的前置探针：上游当天数据是否已就绪，决定要不要启动重型构建。

为什么需要（2026-12-14 的教训）：
原来的三条 cron（07:00 / 08:00 / 09:30）都在 10:00 截止线之前，
截止线一过，当天就再没有任何运行。上游若 10 点后仍未发布
（12-14 当天到 10:20 六个源全都还是 12-13 的日期），
当天海报只能等明天；而明天取的是明天的日期，这一天就被整段跳过。

所以补了 10:30 之后的若干条 cron。但每条补位都要装 CJK 字体、
Python 依赖和 Chromium，约 3–5 分钟；上游没发时这几分钟纯属浪费。
这个探针只用标准库取一次数，几十秒内给出结论：

- 数据已就绪          → 照常构建
- 未就绪但仍在截止线前 → 照常构建（build 里的 wait_for_today 会继续等）
- 未就绪且已过截止线   → 跳过构建，等下一条 cron 再试

**截止线前绝不能因为「未就绪」就跳过**，否则 07:00 / 08:00 / 09:30
这三条等待型任务的语义会被破坏——它们本来就是要等上游的。

只在 GitHub Actions 里写 READY 到 GITHUB_OUTPUT；本地运行只打印，
便于手动核对上游到底发了没有。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import news  # noqa: E402

# 必须与 generate.DEFAULT_DEADLINE 一致，否则补位时机整体错位
# （tests/test_generate.py 里有断言守护这个一致）。
DEFAULT_DEADLINE = "11:00"


def _deadline_for(target: dt.date, hhmm: str) -> dt.datetime:
    hour, minute = (int(x) for x in hhmm.split(":"))
    return dt.datetime.combine(target, dt.time(hour, minute), tzinfo=news.BJ)


def decide(
    *,
    ready: bool,
    error: str,
    now: dt.datetime,
    deadline: dt.datetime,
) -> tuple[bool, str]:
    """返回 (是否继续构建, 原因)。任何判断都只落在「要不要跑重型步骤」上。"""
    if ready:
        return True, "当天数据已就绪，照常构建"

    if now < deadline:
        return (
            True,
            f"尚未发布（{error[:100]}），但仍在 {deadline:%H:%M} 截止线前，"
            f"交给 build 继续等待",
        )

    return (
        False,
        f"已过 {deadline:%H:%M} 截止线且上游仍未发布（{error[:100]}），"
        f"跳过本次重型构建，等下一条 cron",
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="判断上游当天数据是否已就绪")
    p.add_argument("--date", help="目标日期 YYYY-MM-DD，默认今天（北京时间）")
    p.add_argument(
        "--deadline",
        default=DEFAULT_DEADLINE,
        help=f"截止时间（北京时间 HH:MM，默认 {DEFAULT_DEADLINE}）",
    )
    p.add_argument("--now", help="测试用：指定当前时间（ISO 格式），默认取系统时间")
    args = p.parse_args(argv)

    now = (
        dt.datetime.fromisoformat(args.now)
        if args.now
        else dt.datetime.now(news.BJ)
    )
    if now.tzinfo is None:
        now = now.replace(tzinfo=news.BJ)

    target = dt.date.fromisoformat(args.date) if args.date else now.astimezone(news.BJ).date()

    ready = False
    error = ""
    source = ""
    try:
        daily = news.fetch_daily(target)
    except Exception as exc:  # 任何失败都只是「未就绪」，不是崩溃
        error = str(exc)
    else:
        ready = True
        source = str(daily.get("source") or "")

    run, reason = decide(
        ready=ready,
        error=error,
        now=now,
        deadline=_deadline_for(target, args.deadline),
    )
    print(f"[probe] {target.isoformat()} {reason}")
    if source:
        print(f"[probe] 来源 {source}")

    # 在 GitHub Actions 里写入 step output；本地运行只打印
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"READY={1 if run else 0}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())