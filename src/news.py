"""获取「60 秒读懂世界」当日 15 条新闻，按实测可靠性依次尝试多个数据源。

数据源分两类，返回体结构不同，但校验口径一致（都以 `date` / `news` 为准）：

1. **静态数据仓库**（kind="static"）
   vikiboss/60s-static-host 的 `static/60s/{date}.json`。上游机器人抓取后直接
   落盘成静态文件，我们经 raw.githubusercontent / jsDelivr 直连读取。
   文件本身就是 `data` 本体（没有 code/message 外壳），日期不存在时返回 404。
   **这条路径完全不经过 Cloudflare 限流**，是当前最稳的来源。

2. **60s API 实例**（kind="api"）
   `/v2/60s`，返回 `{"code":200,"message":...,"data":{...}}`。

为什么不再把官方主站放第一位（2026-12-04 事故的结论）：
- 主站 `60s-api.viki.moe` 与 `60s.viki.moe` 已被 Cloudflare 限流：同一 IP
  第 1 次 200、**第 2 次起连续 429**，响应体是 `error code: 1015`，
  而 **HTTP 状态码仍然返回 200**（所以只看状态码会误判成功）。
- 上游 readme 现已明写「主域名每日请求额度有限，限流配置较严格，
  仅供开发调试使用」。
- 当天任务 08:36 启动后反复重试，直到 08:45 截止线一次都没取到；
  而上游数据其实 08:20 就已发布——失败纯粹由限流造成，不是数据没到。
- 因此把静态仓库与社区公共实例排在前面，官方主站降级为最后兜底。

本模块只做取数与完整性校验，不改写、不截断、不重排文案——
"新闻归纳呆板"的根因是旧的摘要截断规则，保留接口原文才有完整语义。
"""
from __future__ import annotations

import datetime as dt
import json
import time
import urllib.request
from typing import NamedTuple, Sequence

NEWS_COUNT = 15


class Source(NamedTuple):
    """一个数据源。`url` 里的 `{date}` 会替换成目标日期（仅静态源需要）。"""

    url: str
    kind: str  # "static" | "api"


# 顺序就是尝试顺序，按实测可靠性排，不要按「是否官方」排。
# 2026-12-04 实测：raw 8/8、三个社区实例各 6/6 全部成功；
# 主站与 60s.viki.moe 则是「第 1 次 200、第 2 次起全 429」。
#
# jsDelivr 排在 raw 之后：它走 CDN 缓存，新数据可能滞后几分钟到数小时，
# 因此只作为 raw 不可达时的备份，不做首选。
SOURCES = (
    # —— 静态数据仓库：绕过 Cloudflare 限流，且支持按日期取历史 ——
    Source("https://raw.githubusercontent.com/vikiboss/60s-static-host/main/static/60s/{date}.json", "static"),
    Source("https://cdn.jsdelivr.net/gh/vikiboss/60s-static-host@main/static/60s/{date}.json", "static"),
    # —— 社区公共实例：与官方同源，实测稳定 ——
    Source("https://60s.coolsong.com/v2/60s", "api"),
    Source("https://60s.crystelf.top/v2/60s", "api"),
    Source("https://60s.okbaike.com/v2/60s", "api"),
    # —— 官方主站：额度有限，最后兜底 ——
    Source("https://60s-api.viki.moe/v2/60s", "api"),
)

# 单条超过这个长度说明接口数据异常，宁可失败也不生成畸形长条目
MAX_RAW_CHARS = 300

BJ = dt.timezone(dt.timedelta(hours=8))


class NewsError(RuntimeError):
    """新闻接口不可用或数据无效。不返回空列表冒充当日数据。"""


def _check(payload: object, target: dt.date) -> dict:
    """校验并返回 `data`。同时兼容 API 外壳与静态文件的裸 data。

    静态数据仓库的 `{date}.json` 内容就是 `data` 本体，没有 `code`/`message`
    外层；API 实例则是 `{"code":200,"data":{...}}`。两种都在这里统一，
    免得为「一个源」写两条校验路径、日后改动漏掉其中一条。
    """
    data = _unwrap(payload)
    if data.get("date") != target.isoformat():
        raise NewsError(f"新闻日期 {data.get('date')} 与目标日期 {target.isoformat()} 不符")

    news = data.get("news")
    if (
        not isinstance(news, list)
        or len(news) != NEWS_COUNT
        or any(not isinstance(item, str) or not item.strip() for item in news)
    ):
        size = len(news) if isinstance(news, list) else "非列表"
        raise NewsError(f"新闻必须是 {NEWS_COUNT} 条非空文字，实际 {size}")

    texts = [item.strip() for item in news]
    if len(set(texts)) != NEWS_COUNT:
        raise NewsError("新闻包含重复条目")
    too_long = [len(t) for t in texts if len(t) > MAX_RAW_CHARS]
    if too_long:
        raise NewsError(f"新闻条目长度异常，最长 {max(too_long)} 字")
    return {**data, "news": texts}


def _unwrap(payload: object) -> dict:
    """剥掉 API 的 `{"code","data"}` 外壳；已经是裸 data 就原样返回。"""
    if not isinstance(payload, dict):
        raise NewsError("响应不是 JSON 对象")
    if "code" in payload:
        code = payload.get("code")
        if code != 200:
            raise NewsError(f"接口返回失败（code={code!r}）")
        data = payload.get("data")
    else:
        data = payload
    if not isinstance(data, dict):
        raise NewsError("接口 data 字段无效")
    return data


# Cloudflare 限流时 **HTTP 状态码仍是 200**，正文却是纯文本错误，
# 只看状态码会误判成成功。这里显式识别，便于在日志里一眼看出是被限流。
_BLOCKED_MARKERS = ("error code: 1015", "error code: 1020", "Just a moment", "Attention Required")


def _looks_blocked(text: str) -> bool:
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in _BLOCKED_MARKERS)


def _fetch_one(
    target: dt.date,
    timeout: int = 20,
    *,
    kinds: tuple[str, ...] | None = None,
) -> dict:
    """按 SOURCES 顺序取回并校验 target 当天数据，失败自动换下一个源。

    `kinds` 可限定只用某类源（如只走 static 取历史）；None 表示全部。
    """
    errors: list[str] = []
    for source in SOURCES:
        if kinds is not None and source.kind not in kinds:
            continue
        url = (
            source.url.format(date=target.isoformat())
            if source.kind == "static"
            else source.url
        )
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", "replace")
            if _looks_blocked(raw):
                raise NewsError("被 Cloudflare 限流（HTTP 200 但正文是 error code）")
            payload = json.loads(raw)
            return {**_check(payload, target), "source": url}
        except Exception as exc:  # 网络、限流、JSON、校验失败都换下一个源
            errors.append(f"{source.kind} {url}: {type(exc).__name__}: {exc}")

    raise NewsError("所有新闻接口均失败：" + "; ".join(errors))


def previous_day_news(target: dt.date, timeout: int = 20) -> list[str] | None:
    """取 target 前一天的 15 条正文，用于识别「只改日期、不换内容」的上游故障。

    只走静态源：API 实例只给最新一期，按日期取历史的能力只有静态仓库有。
    取不到返回 None——无法比对时不拦发布（宁可照常出图，也不能因为比对失败断档）。
    """
    try:
        previous = _fetch_one(target - dt.timedelta(days=1), timeout, kinds=("static",))
    except NewsError:
        return None
    return list(previous["news"])


def is_same_as_previous_day(
    target: dt.date, texts: Sequence[str], timeout: int = 20
) -> bool:
    """今天的 15 条正文与前一天完全一致 → 上游复用了旧内容，视为未发布。

    2026-12-16 实况：上游把 12-15 的 15 条原样复制、只改了 date /
    image / created 三个字段，正文一字未变。只看 date 会把它当成新一期。
    """
    previous = previous_day_news(target, timeout=timeout)
    if previous is None:
        return False
    return [text.strip() for text in texts] == previous


def fetch_daily(target: dt.date, timeout: int = 20) -> dict:
    """返回接口 data（含 news / tip / date / link 等），失败自动换下一个源。

    `source` 记录实际命中的完整 URL（静态源已代入日期），便于排查。

    日期字段对了不代表内容真的更新了：上游故障时会把前一天的正文原样搬过来、
    只改日期（2026-12-16 实际发生）。所以这里再跟前一天真正文比一次，完全
    相同就抛错当作「还没发布」——交给 wait_for_today 继续等，到点后走撤回。
    """
    daily = _fetch_one(target, timeout)
    if is_same_as_previous_day(target, daily["news"], timeout=timeout):
        raise NewsError(
            f"{target.isoformat()} 的 {NEWS_COUNT} 条正文与前一天完全相同"
            "（上游疑似只改了日期、未更新内容），按未发布处理"
        )
    return daily


def fetch_news(target: dt.date, timeout: int = 20) -> list[str]:
    """只要 15 条文案，顺序与接口一致。"""
    return fetch_daily(target, timeout=timeout)["news"]


def wait_for_today(
    target: dt.date,
    *,
    deadline: dt.datetime,
    interval: int = 180,
    timeout: int = 20,
    sleep=time.sleep,
    clock=lambda: dt.datetime.now(BJ),
) -> dict:
    """等到接口真的发布 target 当天的那一期，或到 deadline 放弃。

    为什么需要等待：GitHub Actions 的 schedule 存在明显排队延迟
    （实测 cron 名义 08:15，实际 09:12–09:19 才启动，延迟近一小时），
    而 60 秒接口通常 07:48 前后才更新。若只在固定时刻取一次，
    要么取到昨天的，要么因为排队错过发送时间。
    所以策略是「提前触发 + 任务内等到当天数据就绪」。

    sleep / clock 可注入，便于测试不真的睡觉。
    """
    attempt = 0
    last_error = ""
    while True:
        attempt += 1
        try:
            daily = fetch_daily(target, timeout=timeout)
            print(f"      第 {attempt} 次尝试取得 {daily['date']} 数据，等待结束")
            return daily
        except Exception as exc:
            last_error = str(exc)

        now = clock()
        if now >= deadline:
            raise NewsError(
                f"等到 {deadline.isoformat()} 截止仍未取得 {target.isoformat()} 当天数据"
                f"（{last_error}）"
            )

        remaining = (deadline - now).total_seconds()
        wait = min(interval, max(int(remaining), 1))
        print(
            f"      [{now:%H:%M:%S} 北京] 第 {attempt} 次未就绪：{last_error[:120]}；"
            f"{wait}s 后重试（截止 {deadline:%H:%M}）"
        )
        sleep(wait)
