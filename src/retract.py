#!/usr/bin/env python3
"""截止线后仍未发布当天新闻时，撤回上一张海报。

规则（2026-12-14 定稿）：
    每天 11:00 为截止线。到点上游仍未发布当天数据，当天就不再生成，
    并且必须把上一张海报下架——否则插件会把昨天的图当成今天的新闻发出去。

为什么不能只是「不更新」：
    latest.png 是固定文件名，只要它还在线上，插件就会拿到它；
    Pages 还有 CDN 缓存，日志里「今天没跑」和「今天发了旧图」在外部完全一样。
    宁可让插件取不到图，也不能让它发旧闻。

撤回的形态：
    - 删除 output/latest.png（按日期的归档图 2026-xx-xx.png 保留，便于回溯）
    - 把 output/latest.json 改写为 status=unpublished 的撤销记录，
      明确带上被撤回的日期，让下游能区分「今天没发」与「从来没发过」。
    - index.html 不含图片直链以外的状态，无需改动：图没了，直链自然 404。

幂等：重复执行安全。没有 latest.png 时只刷新 json，不报错。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys

BJ = dt.timezone(dt.timedelta(hours=8))
OUTPUT_DIR = pathlib.Path(__file__).resolve().parent.parent / "output"
LATEST_PNG = OUTPUT_DIR / "latest.png"
LATEST_JSON = OUTPUT_DIR / "latest.json"


def retract(*, now: dt.datetime, reason: str) -> tuple[bool, str]:
    """撤回 latest.png，并把 latest.json 标记为今日未发布。

    返回 (是否改动, 说明)。只有真的删掉了 png 或 json 状态发生变化时
    才返回 True——CI 靠它决定要不要重新部署，
    否则每小时一次的补位都会白白把同一份产物再传一遍。
    """
    today = now.astimezone(BJ).date().isoformat()
    changed = False

    # 已经被撤回过且日期匹配，就不重复写，避免无意义的部署
    previous: dict = {}
    if LATEST_JSON.exists():
        try:
            previous = json.loads(LATEST_JSON.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            previous = {}

    if LATEST_PNG.exists():
        LATEST_PNG.unlink()
        changed = True

    already = previous.get("status") == "unpublished" and previous.get("date") == today

    # 已经撤回过今天，就沿用首次撤回时记下的 retracted_date。
    # 若照抄 previous["date"]（此时已是今天）会把「撤掉的是哪一天」
    # 覆盖成今天，跑第二次后信息就永久丢失。
    retracted_date = (
        previous.get("retracted_date") if already else previous.get("date")
    )

    record = {
        "status": "unpublished",
        "date": today,
        "reason": reason,
        "retracted_at_utc": now.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
        # 撤掉的到底是哪一天，必须留下，否则事后无法判断
        # 「昨天发过、今天撤回」和「昨天也没发」
        "retracted_date": retracted_date,
        "retracted_png": retracted_date is not None,
        "news": [],
    }

    same = (
        already
        and previous.get("retracted_date") == record["retracted_date"]
        and previous.get("reason") == record["reason"]
    )
    if not same:
        LATEST_JSON.parent.mkdir(parents=True, exist_ok=True)
        LATEST_JSON.write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        changed = True

    note = (
        f"已撤回 {record['retracted_date'] or '(无)'} 的海报，"
        f"{today} 标记为未发布"
    )
    return changed, note


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="撤回当天仍未发布的海报")
    parser.add_argument(
        "--reason",
        default="截止线已过，上游仍未发布当天数据",
        help="写入 latest.json 的撤回原因",
    )
    parser.add_argument(
        "--now",
        help="测试用：覆盖当前时间（ISO 8601），默认取系统时间",
    )
    args = parser.parse_args(argv)

    now = dt.datetime.now(BJ)
    if args.now:
        parsed = dt.datetime.fromisoformat(args.now.replace("Z", "+00:00"))
        now = parsed if parsed.tzinfo else parsed.replace(tzinfo=BJ)

    changed, note = retract(now=now, reason=args.reason)
    print(("[撤回] " if changed else "[保持] ") + note)
    return 0


if __name__ == "__main__":
    sys.exit(main())
