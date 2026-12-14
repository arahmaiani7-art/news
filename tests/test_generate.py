"""取数与生成流程的测试。

直接用 stdlib unittest，不引入 pytest —— 项目依赖越少越好。

    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import collections
import datetime as dt
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import content  # noqa: E402
import generate  # noqa: E402
import motto  # noqa: E402
import news  # noqa: E402
import probe  # noqa: E402
import should_skip  # noqa: E402


def _payload(date: str = "2026-11-20", texts: list[str] | None = None) -> dict:
    if texts is None:
        texts = [f"第{i}条新闻内容，包含具体数字与主体，长度足以通过校验" for i in range(15)]
    return {
        "code": 200,
        "data": {"date": date, "news": texts, "tip": "微语", "link": "https://example.com"},
    }


class _FakeResponse:
    def __init__(self, payload):
        self._buf = io.BytesIO(json.dumps(payload, ensure_ascii=False).encode())

    def read(self, *args):
        return self._buf.read(*args)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestNewsCheck(unittest.TestCase):
    """接口数据完整性校验：宁可失败，不生成残缺海报。"""

    target = dt.date(2026, 11, 20)

    def test_accepts_valid_payload(self):
        data = news._check(_payload(), self.target)
        self.assertEqual(len(data["news"]), 15)

    def test_rejects_wrong_date(self):
        with self.assertRaises(news.NewsError):
            news._check(_payload(date="2026-11-19"), self.target)

    def test_rejects_wrong_count(self):
        with self.assertRaises(news.NewsError):
            news._check(_payload(texts=["只有一条"]), self.target)

    def test_rejects_duplicates(self):
        texts = ["完全相同的一条新闻内容，长度足够"] * 15
        with self.assertRaises(news.NewsError):
            news._check(_payload(texts=texts), self.target)

    def test_rejects_blank_item(self):
        texts = [f"第{i}条新闻内容，长度足够通过校验的占位文本" for i in range(15)]
        texts[3] = "   "
        with self.assertRaises(news.NewsError):
            news._check(_payload(texts=texts), self.target)

    def test_rejects_error_code(self):
        with self.assertRaises(news.NewsError):
            news._check({"code": 500, "data": {}}, self.target)

    def test_rejects_absurdly_long_item(self):
        texts = [f"第{i}条新闻内容" for i in range(15)]
        texts[0] = "长" * (news.MAX_RAW_CHARS + 1)
        with self.assertRaises(news.NewsError):
            news._check(_payload(texts=texts), self.target)


class TestFetchFallback(unittest.TestCase):
    """主站失败要自动落到镜像；全失败要抛错而不是返回空列表。"""

    target = dt.date(2026, 11, 20)

    def test_falls_back_to_mirror(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise OSError("主站挂了")
            return _FakeResponse(_payload())

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            data = news.fetch_daily(self.target)

        expected = news.SOURCES[1].url.format(date=self.target.isoformat())
        self.assertEqual(data["source"], expected)
        self.assertEqual(len(data["news"]), 15)

    def test_all_sources_failing_raises(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("全挂")):
            with self.assertRaises(news.NewsError):
                news.fetch_daily(self.target)

    def test_static_source_without_code_wrapper_is_accepted(self):
        """静态数据仓库的文件就是裸 data，没有 code/message 外壳，必须能用。

        2026-12-04 事故后把静态仓库提到首选，若校验仍硬性要求 code==200，
        首选项会 100% 失败——这条测试守住这个兼容点。
        """
        bare = _payload()["data"]
        self.assertNotIn("code", bare)

        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(bare)):
            data = news.fetch_daily(self.target)

        self.assertEqual(data["date"], self.target.isoformat())
        self.assertEqual(len(data["news"]), 15)

    def test_static_source_url_gets_date_substituted(self):
        """静态源 URL 必须代入目标日期，否则会一直读同一个不存在的路径。"""
        seen = []

        def fake_urlopen(request, timeout=0):
            seen.append(request.full_url)
            return _FakeResponse(_payload())

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            news.fetch_daily(self.target)

        self.assertIn(self.target.isoformat(), seen[0])
        self.assertNotIn("{date}", seen[0])

    def test_cloudflare_1015_with_http_200_triggers_failover(self):
        """限流时 HTTP 仍是 200，正文是 error code: 1015——必须换源，不能当成功。"""

        class _BlockedResponse:
            def __init__(self, body: str):
                self._buf = io.BytesIO(body.encode())

            def read(self, *args):
                return self._buf.read(*args)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            if len(calls) == 1:
                return _BlockedResponse("error code: 1015")
            return _FakeResponse(_payload())

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            data = news.fetch_daily(self.target)

        self.assertEqual(len(calls), 2, "被限流后应继续尝试下一个源")
        self.assertEqual(len(data["news"]), 15)

    def test_cloudflare_1015_reported_as_rate_limited(self):
        """全部被限流时，错误信息要指出是限流，便于排障时一眼定位。"""

        class _BlockedResponse:
            def read(self, *args):
                return b"error code: 1015"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with mock.patch("urllib.request.urlopen", return_value=_BlockedResponse()):
            with self.assertRaises(news.NewsError) as ctx:
                news.fetch_daily(self.target)

        self.assertIn("限流", str(ctx.exception))

    def test_static_sources_come_before_official_api(self):
        """回归测试：官方主站已被限流，不能再排在第一位。

        2026-12-04 的事故根因就是它排第一、第 2 次请求起连续 429，
        任务在 08:45 截止前一次都没取到数据。
        """
        first = news.SOURCES[0]
        self.assertEqual(first.kind, "static")
        self.assertIn("60s-static-host", first.url)

        official = [i for i, s in enumerate(news.SOURCES) if "60s-api.viki.moe" in s.url]
        self.assertTrue(official, "官方主站应作为兜底保留")
        self.assertGreater(official[0], 0, "官方主站不能排第一位")

    def test_static_source_supports_historical_date(self):
        """历史补跑依赖静态源按日期取数，API 实例只给最新一期。

        这条守住「静态源必须排在最前」：一旦被挪到 API 之后，
        `--date` 补跑旧日期会先被 API 的「日期不符」耗尽，静默退化为不可用。
        """
        static = [s for s in news.SOURCES if s.kind == "static"]
        self.assertTrue(static, "必须保留至少一个静态源以支持历史补跑")
        for s in static:
            self.assertIn("{date}", s.url, f"静态源 URL 必须含日期占位符：{s.url}")

        first_api = next(
            (i for i, s in enumerate(news.SOURCES) if s.kind == "api"), len(news.SOURCES)
        )
        last_static = max(i for i, s in enumerate(news.SOURCES) if s.kind == "static")
        self.assertLess(last_static, first_api, "所有静态源都应排在 API 之前")


class TestShouldSkip(unittest.TestCase):
    """第二条 cron 的幂等跳过。核心安全要求：任何不确定都不能跳过。"""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.meta = self.tmp / "latest.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, **fields):
        base = {"date": "2026-11-23", "generated_at_utc": "2026-11-23T03:12:37+00:00"}
        base.update(fields)
        self.meta.write_text(json.dumps(base), encoding="utf-8")

    def _now(self, hhmm="08:00"):
        hour, minute = (int(x) for x in hhmm.split(":"))
        return dt.datetime(2026, 11, 23, hour, minute, tzinfo=should_skip.BJ)

    def test_skips_when_already_generated_after_cutoff(self):
        self._write()
        skip, reason = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertTrue(skip, reason)
        self.assertIn("跳过", reason)

    def test_generates_when_meta_missing(self):
        skip, reason = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertFalse(skip)
        self.assertIn("不存在", reason)

    def test_generates_when_date_is_yesterday(self):
        """第二条 cron 跨到新的一天时必须重新生成，不能被昨天的产物骗过去。"""
        self._write(date="2026-11-22")
        skip, reason = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertFalse(skip)
        self.assertIn("不是今天", reason)

    def test_generates_when_generated_before_cutoff(self):
        """07:00 前生成的是手动补跑产物，说明主任务还没跑，08:00 必须照常生成。"""
        self._write(generated_at_utc="2026-11-22T20:30:00+00:00")  # 北京 04:30
        skip, reason = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertFalse(skip)
        self.assertIn("早于主任务", reason)

    def test_generates_when_field_missing(self):
        self._write(generated_at_utc=None)
        skip, _ = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertFalse(skip)

    def test_generates_when_json_is_corrupt(self):
        self.meta.write_text("{not json", encoding="utf-8")
        skip, reason = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertFalse(skip)
        self.assertIn("读取", reason)

    def test_generates_when_timestamp_unparsable(self):
        self._write(generated_at_utc="昨天下午")
        skip, _ = should_skip.should_skip(self.meta, now=self._now("08:00"))
        self.assertFalse(skip)

    def test_writes_github_output(self):
        """脚本要真的把 SKIP 写进 GITHUB_OUTPUT，否则 workflow 判断不到。"""
        self._write()
        out = self.tmp / "out.txt"
        env = {"GITHUB_OUTPUT": str(out), "PATH": os.environ["PATH"]}
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "src" / "should_skip.py"),
                "--meta",
                str(self.meta),
                "--now",
                "2026-11-23T00:00:00+00:00",
            ],
            check=True,
            env=env,
            capture_output=True,
        )
        self.assertIn("SKIP=1", out.read_text(encoding="utf-8"))


class TestProbe(unittest.TestCase):
    """补位 cron 的前置探针。

    安全要求只有一条：截止线之前「未就绪」绝不能导致跳过，
    否则 07:00 / 08:00 / 09:30 三条「提前触发 + 任务内等待」的语义
    会被悄悄破坏——它们本来就是要等上游的。
    """

    target = dt.date(2026, 12, 14)

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _at(self, hhmm):
        hour, minute = (int(x) for x in hhmm.split(":"))
        return dt.datetime.combine(self.target, dt.time(hour, minute), tzinfo=news.BJ)

    def test_ready_always_builds(self):
        run, _ = probe.decide(
            ready=True, error="", now=self._at("23:00"), deadline=self._at("10:00")
        )
        self.assertTrue(run)

    def test_not_ready_before_deadline_still_builds(self):
        run, reason = probe.decide(
            ready=False, error="404", now=self._at("07:00"), deadline=self._at("10:00")
        )
        self.assertTrue(run, "截止线前未就绪必须照常构建并继续等待")
        self.assertIn("等待", reason)

    def test_not_ready_at_deadline_skips(self):
        run, reason = probe.decide(
            ready=False,
            error="日期不符",
            now=self._at("10:00"),
            deadline=self._at("10:00"),
        )
        self.assertFalse(run, "截止线已到仍未发布，应跳过重型构建")
        self.assertIn("跳过", reason)

    def test_not_ready_after_deadline_skips(self):
        run, reason = probe.decide(
            ready=False, error="404", now=self._at("10:30"), deadline=self._at("10:00")
        )
        self.assertFalse(run, "已过截止线仍未发布应跳过重型构建")
        self.assertIn("跳过", reason)

    def test_deadline_matches_generate(self):
        """探针与 generate 的截止线必须一致，否则补位时机整体错位。"""
        self.assertEqual(probe.DEFAULT_DEADLINE, generate.DEFAULT_DEADLINE)

    def _run(self, now, fetch):
        out = self.tmp / "gh_output"
        with mock.patch.object(probe.news, "fetch_daily", fetch):
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}):
                probe.main(["--now", now])
        return out.read_text(encoding="utf-8")

    def test_writes_ready_when_upstream_has_today(self):
        text = self._run(
            "2026-12-14T09:00:00+08:00",
            lambda target: {"date": target.isoformat(), "news": [], "source": "static"},
        )
        self.assertIn("READY=1", text)

    def test_writes_not_ready_when_late_and_still_stale(self):
        """12-14 的真实复现：过了截止线，六个源都还是前一天的日期。"""

        def stale(target):
            raise news.NewsError(f"新闻日期 2026-12-13 与目标日期 {target.isoformat()} 不符")

        text = self._run("2026-12-14T10:30:00+08:00", stale)
        self.assertIn("READY=0", text)

    def test_same_stale_data_waits_in_morning_but_skips_at_night(self):
        """同一份「未就绪」，07:00 必须继续等，10:30 才允许跳过。"""

        def stale(target):
            raise news.NewsError("还没更新")

        self.assertIn("READY=1", self._run("2026-12-14T07:00:00+08:00", stale))
        self.assertIn("READY=0", self._run("2026-12-14T10:30:00+08:00", stale))


class TestWorkflowCatchUp(unittest.TestCase):
    """10:00 截止线之后必须有补位 cron，否则上游晚发一整天就整段断档。

    2026-12-14 事故：三条 cron 全在截止线前，10:20 时上游仍未发布，
    当天再没有任何运行；次日 07:00 取的是次日日期，12-14 被跳过。
    """

    def _workflow(self) -> str:
        return (ROOT / ".github" / "workflows" / "daily-news.yml").read_text(
            encoding="utf-8"
        )

    def _cron_hours_bj(self) -> list[int]:
        hours = []
        for m in re.finditer(r'- cron:\s*"\d+\s+(\d+)\s', self._workflow()):
            hours.append((int(m.group(1)) + 8) % 24)
        return hours

    def test_crons_are_parsable(self):
        hours = self._cron_hours_bj()
        self.assertGreaterEqual(len(hours), 3, f"cron 解析异常：{hours}")

    def test_keeps_early_morning_main_cron(self):
        self.assertIn(7, self._cron_hours_bj(), "主任务 07:00 不能被删")

    def test_has_catch_up_crons_after_deadline(self):
        deadline_hour = int(generate.DEFAULT_DEADLINE.split(":")[0])
        late = [h for h in self._cron_hours_bj() if h >= deadline_hour]
        self.assertGreaterEqual(
            len(late),
            4,
            f"截止线 {generate.DEFAULT_DEADLINE} 之后补位太少：{sorted(late)}",
        )

    def test_build_is_gated_by_probe(self):
        wf = self._workflow()
        self.assertIn("src/probe.py", wf, "workflow 没调用探针")
        self.assertRegex(
            wf,
            r"if:.*needs\.probe\.outputs\.ready\s*==\s*'1'",
            "build 必须被探针门控，否则上游没发也会空装 Chromium",
        )


class TestWaitForToday(unittest.TestCase):
    """定时任务的核心：数据晚到要等，等到截止就失败，不能空转或早退。"""

    target = dt.date(2026, 11, 20)

    def _deadline(self, hhmm="08:45"):
        hour, minute = (int(x) for x in hhmm.split(":"))
        return dt.datetime.combine(self.target, dt.time(hour, minute), tzinfo=news.BJ)

    def _clock(self, start):
        """可推进的假时钟：每次 sleep 都把时间往前推，模拟真实流逝。"""
        state = {"now": start}

        def clock():
            return state["now"]

        def sleep(seconds):
            state["now"] += dt.timedelta(seconds=seconds)

        return clock, sleep, state

    def test_returns_immediately_when_ready(self):
        clock, sleep, _ = self._clock(self._deadline("07:00"))
        with mock.patch.object(news, "fetch_daily", return_value={"date": "2026-11-20", "news": []}):
            data = news.wait_for_today(
                self.target, deadline=self._deadline(), sleep=sleep, clock=clock
            )
        self.assertEqual(data["date"], "2026-11-20")
        self.assertEqual(clock(), self._deadline("07:00"), "数据已就绪就不该推进时间")

    def test_retries_until_data_arrives(self):
        """前两次还是昨天的数据，第三次才发布——必须等到第三次。"""
        results = [
            news.NewsError("新闻日期 2026-11-19 与目标日期 2026-11-20 不符"),
            news.NewsError("网络抖动"),
            {"date": "2026-11-20", "news": ["ok"]},
        ]

        def fake_fetch(target, timeout=20):
            item = results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        clock, sleep, _ = self._clock(self._deadline("07:00"))
        with mock.patch.object(news, "fetch_daily", fake_fetch):
            data = news.wait_for_today(
                self.target,
                deadline=self._deadline(),
                interval=60,
                sleep=sleep,
                clock=clock,
            )

        self.assertEqual(data["news"], ["ok"])
        self.assertEqual(results, [], "第三次应该成功并停止重试")
        self.assertEqual(clock(), self._deadline("07:02"), "两次重试各等 60 秒")

    def test_raises_when_deadline_passed(self):
        """截止时间已过且数据仍未就绪，必须抛错（上游失败不能静默）。"""
        past = self._deadline("08:45")
        clock, sleep, _ = self._clock(past + dt.timedelta(minutes=1))
        with mock.patch.object(news, "fetch_daily", side_effect=news.NewsError("还是昨天")):
            with self.assertRaises(news.NewsError) as ctx:
                news.wait_for_today(
                    self.target, deadline=past, sleep=sleep, clock=clock
                )
        self.assertIn("仍未取得", str(ctx.exception))
        self.assertEqual(clock(), past + dt.timedelta(minutes=1), "超时后不该再等")

    def test_sleep_never_exceeds_remaining_time(self):
        """接近截止时最后一次 sleep 不能超过剩余时间，避免睡过头。"""
        deadline = self._deadline("08:45")
        clock, sleep, _ = self._clock(deadline - dt.timedelta(seconds=10))
        slept = []

        def recording_sleep(seconds):
            slept.append(seconds)
            sleep(seconds)

        with mock.patch.object(news, "fetch_daily", side_effect=news.NewsError("还没更新")):
            with self.assertRaises(news.NewsError):
                news.wait_for_today(
                    self.target,
                    deadline=deadline,
                    interval=3600,
                    sleep=recording_sleep,
                    clock=clock,
                )

        self.assertEqual(slept, [10], f"应只睡剩余的 10 秒，实际 {slept}")


class TestValidate(unittest.TestCase):
    def _items(self, n=15):
        return [{"text": f"第{i}条内容长度足够通过校验"} for i in range(n)]

    def test_rejects_wrong_count(self):
        with self.assertRaises(ValueError):
            content.validate(self._items(1), count=15)

    def test_rejects_duplicates(self):
        items = self._items(15)
        items[4]["text"] = items[0]["text"]
        with self.assertRaises(ValueError):
            content.validate(items, count=15)

    def test_rejects_empty_and_newline(self):
        items = self._items(15)
        items[0]["text"] = "  "
        with self.assertRaises(ValueError):
            content.validate(items, count=15)

        items[0]["text"] = "第一行\n第二行"
        with self.assertRaises(ValueError):
            content.validate(items, count=15)

    def test_rejects_over_limit(self):
        items = self._items(15)
        items[2]["text"] = "长" * (content.MAX_CHARS + 1)
        with self.assertRaises(ValueError):
            content.validate(items, count=15)

    def test_accepts_valid(self):
        content.validate(self._items(15), count=15)

    def test_limit_covers_real_feed(self):
        """接口最长条目实测约 55 字，上限必须留出余量。"""
        self.assertGreaterEqual(content.MAX_CHARS, 60)


class TestMotto(unittest.TestCase):
    """页头格言的确定性轮换。这些性质比具体文案更重要，加条目时不能破坏。"""

    def test_pool_size_is_rotation_period(self):
        self.assertEqual(len(motto.MOTTOS), 120)

    def test_no_duplicates(self):
        """有重复就可能让相邻两天撞成同一句，破坏「跨天必换」。"""
        dups = [m for m, n in collections.Counter(motto.MOTTOS).items() if n > 1]
        self.assertEqual(dups, [], f"格言池有重复条目：{dups}")

    def test_every_motto_within_length_limit(self):
        """页头是固定宽度红条，超长会换行挤压 FRIDAY 与农历。"""
        over = [(i, m) for i, m in enumerate(motto.MOTTOS, 1) if len(m) > motto.MAX_LEN]
        self.assertEqual(over, [], f"以下格言超过 {motto.MAX_LEN} 字：{over}")

    def test_no_blank_entries(self):
        for i, m in enumerate(motto.MOTTOS, 1):
            self.assertTrue(m.strip(), f"第 {i} 条为空")

    def test_same_day_is_stable(self):
        day = dt.date(2026, 11, 24)
        self.assertEqual(motto.pick_motto(day), motto.pick_motto(day))

    def test_consecutive_days_differ(self):
        """连续 400 天任意相邻两天都不能相同，跨池边界也要成立。"""
        start = dt.date(2026, 1, 1)
        for n in range(400):
            a = motto.pick_motto(start + dt.timedelta(days=n))
            b = motto.pick_motto(start + dt.timedelta(days=n + 1))
            self.assertNotEqual(a, b, f"{start + dt.timedelta(days=n)} 与次日撞句")

    def test_covers_whole_pool(self):
        """周期内必须把每条都用到，否则等于池子变小了。"""
        start = dt.date(2026, 1, 1)
        seen = {motto.pick_motto(start + dt.timedelta(days=n)) for n in range(120)}
        self.assertEqual(len(seen), 120)

    def test_full_cycle_returns_to_start(self):
        start = dt.date(2026, 1, 1)
        self.assertEqual(
            motto.pick_motto(start),
            motto.pick_motto(start + dt.timedelta(days=len(motto.MOTTOS))),
        )

    def test_footer_offset_differs_from_header(self):
        """页脚兜底用 offset=1，避免同一张图上下出现同一句话。"""
        for n in range(120):
            day = dt.date(2026, 1, 1) + dt.timedelta(days=n)
            self.assertNotEqual(motto.pick_motto(day), motto.pick_motto(day, offset=1))


class TestRenderResolution(unittest.TestCase):
    """出图分辨率。手机物理宽 1080–1170px，750px 会被放大到发虚。"""

    def test_default_scale_is_3(self):
        """dsf=2 只有 750px 宽，微信铺满屏要放大 1.4–1.6 倍。"""
        import inspect

        from render import render_png

        sig = inspect.signature(render_png)
        self.assertEqual(sig.parameters["scale"].default, 3)

    def test_pixel_size_is_css_size_times_scale(self):
        """json 里 pixel_* 必须是 CSS 尺寸 × scale，否则又是假账。"""
        src = (ROOT / "src" / "render.py").read_text(encoding="utf-8")
        self.assertIn("pixel_width", src)
        self.assertIn("pixel_height", src)
        self.assertIn('metrics["width"] * scale', src)
        self.assertIn('metrics["height"] * scale', src)

    def test_meta_records_real_pixels(self):
        """generate.py 必须把 scale 与 pixel_* 写进 latest.json。"""
        src = (ROOT / "src" / "generate.py").read_text(encoding="utf-8")
        for key in ('"scale"', '"pixel_width"', '"pixel_height"'):
            self.assertIn(key, src)

    def test_template_does_not_force_antialiased(self):
        """白底 #333 小字开 antialiased 会让笔画变细发虚（实测墨水少 18%）。"""
        tpl = (ROOT / "template" / "poster.html").read_text(encoding="utf-8")
        active = [
            ln for ln in tpl.splitlines()
            if "font-smoothing" in ln and not ln.strip().startswith("/*")
            and not ln.strip().startswith("*")
        ]
        # 允许出现在注释里说明为何不用，但不能真的生效
        for ln in active:
            self.assertNotIn("antialiased", ln, f"antialiased 又生效了：{ln}")

    def test_template_width_is_still_375(self):
        """渲染宽度只改视口不改版式；模板宽度变了字号排版会整体失效。"""
        tpl = (ROOT / "template" / "poster.html").read_text(encoding="utf-8")
        self.assertEqual(tpl.count("width: 375px"), 2, "body 与 .poster 应各写一次")


class TestRepoHygiene(unittest.TestCase):
    """防止「仓库状态」与「实际部署状态」背离——这类 bug 排障时极具误导性。

    背景：output/latest.png 曾入库，之后保活步骤只提交 latest.json，
    于是仓库里 png 停在 2026-11-20，而 json 的 date 已到 11-24。
    线上 Pages 正常（走 artifact），但看仓库会得出完全错误的结论。
    """

    def _gitignore(self) -> list[str]:
        text = (ROOT / ".gitignore").read_text(encoding="utf-8")
        return [ln.strip() for ln in text.splitlines()]

    def test_latest_png_is_not_tracked(self):
        """latest.png 走 artifact 部署，入库只会变成过期副本。"""
        lines = [ln for ln in self._gitignore() if ln and not ln.startswith("#")]
        self.assertIn("output/latest.png", lines)

    def test_latest_json_is_tracked(self):
        """latest.json 必须入库：freshness job 靠它在发图前判断当天是否已生成。"""
        lines = [ln for ln in self._gitignore() if ln and not ln.startswith("#")]
        self.assertNotIn("output/latest.json", lines)
        self.assertFalse(
            any(ln in ("output", "output/", "output/*") for ln in lines),
            "不要整目录忽略 output/，latest.json 要入库",
        )

    def test_keeper_only_commits_json(self):
        """保活步骤提交的文件必须与 .gitignore 一致，否则又会造出过期副本。"""
        workflow = (ROOT / ".github" / "workflows" / "daily-news.yml").read_text(
            encoding="utf-8"
        )
        added = [ln.strip() for ln in workflow.splitlines() if "git add" in ln]
        self.assertTrue(added, "未找到保活步骤的 git add")
        for line in added:
            self.assertNotIn(
                "latest.png", line, f"保活不应提交 png（走 artifact）：{line}"
            )
            self.assertIn("latest.json", line, f"保活应只提交 latest.json：{line}")


class TestLatestPngPreservedOnFailure(unittest.TestCase):
    """上游失败时不能破坏已发布的 latest.png。"""

    def _require_latest(self):
        latest = ROOT / "output" / "latest.png"
        if not latest.exists():
            self.skipTest("尚无 latest.png，先跑一次 generate.py")
        return latest

    def test_news_failure_keeps_previous_png(self):
        latest = self._require_latest()
        before = latest.read_bytes()

        with mock.patch.object(generate, "fetch_daily", side_effect=RuntimeError("上游挂了")):
            code = generate.main(["--date", "2026-11-20"])

        self.assertNotEqual(code, 0, "抓取失败应返回非 0")
        self.assertEqual(before, latest.read_bytes(), "latest.png 不应被改动")

    def test_lunar_failure_keeps_previous_png(self):
        latest = self._require_latest()
        before = latest.read_bytes()

        with mock.patch.object(generate, "resolve_date", side_effect=RuntimeError("年历挂了")):
            code = generate.main(["--date", "2026-11-20"])

        self.assertNotEqual(code, 0, "农历失败应返回非 0")
        self.assertEqual(before, latest.read_bytes(), "latest.png 不应被改动")


if __name__ == "__main__":
    unittest.main()
