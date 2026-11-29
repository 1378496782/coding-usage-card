#!/usr/bin/env python3
"""用量统计的回归测试

在项目目录下跑（要用项目的虚拟环境；签名卡那一段还依赖 lark_oapi 和 .env）：
    .venv/bin/python -B -m unittest discover -s tests -v

不读本机真实的用量：用量库、Codex 和 Claude Code 的记录都是现造的临时文件，
日期按“今天”往前推算，哪天跑结果都一样。
"""
import calendar
import datetime
import http.client
import http.server
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import menubar  # noqa: E402
import server  # noqa: E402

BJ = datetime.timezone(datetime.timedelta(hours=8))
UTC = datetime.timezone.utc
BIG = 1_000_000  # 造数据用的倍数，让合计跨过 1000M


def day(offset):
    """北京时间今天往前数 offset 天的日期"""
    return (datetime.datetime.now(BJ) - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")


def date_of(day_no):
    """天序号 -> 日期，和 server.summarize() 里的换算一样"""
    return time.strftime("%Y-%m-%d", time.gmtime(day_no * 86400))


def moment(offset, hour=12, minute=0, second=0):
    """北京时间：今天往前数 offset 天的那一天的这一时刻"""
    return (datetime.datetime.now(BJ) - datetime.timedelta(days=offset)).replace(
        hour=hour, minute=minute, second=second, microsecond=0)


def iso(offset, *clock):
    """会话文件里的 UTC 时间戳"""
    return moment(offset, *clock).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def millis(offset, *clock):
    """用量库和桌面版清单里的毫秒时间戳"""
    return int(moment(offset, *clock).timestamp() * 1000)


def codex_usage(rid, when, inp=0, cached=0, write=0, out=0):
    return {"timestamp": when, "type": "token_usage_record",
            "payload": {"response_id": rid,
                        "usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                  "cache_write_input_tokens": write, "output_tokens": out}}}


def codex_context(model, when):
    return {"timestamp": when, "type": "turn_context", "payload": {"model": model}}


def assistant(mid, when, inp=0, read=0, write=0, out=0, model="claude-opus-5-5", **extra):
    return {"type": "assistant", "timestamp": when, **extra,
            "message": {"id": mid, "role": "assistant", "model": model,
                        "usage": {"input_tokens": inp, "cache_read_input_tokens": read,
                                  "cache_creation_input_tokens": write, "output_tokens": out}}}


def lines(*recs):
    return b"".join(json.dumps(r).encode() + b"\n" for r in recs)


def write(path, data, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def build_fake_usage(root, now):
    """造出三个来源的记录，返回 (用量库, Codex 目录, Claude Code 目录, 桌面版清单目录)"""
    # ZCode：输入含缓存读写。前两行的模型名大小写、写法不同，应归成同一个模型
    db = root / "db.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE model_usage (started_at INTEGER, model_id TEXT, input_tokens INTEGER,"
        " cache_read_input_tokens INTEGER, cache_creation_input_tokens INTEGER,"
        " output_tokens INTEGER, computed_total_tokens INTEGER, session_id TEXT);"
        "CREATE TABLE session (id TEXT, title TEXT);")
    con.executemany("INSERT INTO session VALUES (?, ?)", [("s1", "  --改签名卡 | 大小显示  ")])
    rows = [
        (millis(1, 23, 59, 59), "glm-5.4", 1000, 800, 100, 50, 1050, None),       # 昨天
        (millis(0, 0), "zhipu/GLM-5.4", 2500 * BIG, 1500 * BIG, 300 * BIG, 100 * BIG, 2600 * BIG, "s1"),
        (millis(0, 9), None, 0, 0, 0, 0, 0, "s1"),                                 # 没有模型名
        (millis(29, 12), "GLM-5.3", 50, 0, 0, 10, 60, None),                       # 30 天窗口的最后一天
        (millis(40, 12), "GLM-5.3", 9999, 0, 0, 0, 9999, None),                    # 窗口外
    ]
    con.executemany("INSERT INTO model_usage VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()

    # Codex：模型记在每一轮开头的 turn_context 里
    codex = root / "codex"
    old = now - 10 * 86400
    write(codex / "sessions/2026/01/01/a.jsonl", lines(
        codex_context("gpt-6.2-sol", iso(1, 11)),
        codex_usage("r1", iso(1, 12), 1000, 800, 150, 100),
        codex_usage("r1", iso(1, 12), 1000, 800, 150, 100),     # 同一次请求记了两行
        codex_usage("r2", iso(40, 12), 999999),                 # 窗口外
    ) + b'{"timestamp":"2026-11-25T16:00:05Z","type":"token_usage_record","payload":{"res\n'  # 半行
      + lines(
        codex_context("gpt-6.2-astra", iso(1, 13)),
        codex_usage("r3", iso(0, 2), 10, 0, 0, 5),
    ))
    write(codex / "archived_sessions/b.jsonl", lines(
        codex_context("gpt-6.2-sol", iso(1, 11)),
        codex_usage("r1", iso(1, 12), 1000, 800, 150, 100),     # 和 a.jsonl 是同一次请求
    ))
    write(codex / "archived_sessions/c.jsonl", lines(
        codex_usage("r4", iso(1, 20), 7, 5, 2),                 # 前面没有 turn_context，模型名是空的
    ))
    write(codex / "sessions/2026/01/01/old.jsonl", lines(codex_usage("r5", iso(1, 12), 777)), old)

    # Claude Code 命令行版
    claude = root / "claude"
    write(claude / "proj/a.jsonl", lines(
        assistant("a", iso(1, 12), 100, 800, 50, 100),
        assistant("a", iso(1, 12), 100, 800, 50, 100),          # 一次请求写了多行
        assistant("a", iso(1, 12), 100, 800, 50, 100),
        assistant("b", iso(1, 13), 400, 0, 0, 100),
        assistant("b", iso(1, 13), 700, 0, 0, 100),             # 各行用量不同，取最大的那行
        assistant("c", iso(1, 13, 30)),                         # 出错的请求，用量为 0
        assistant("d", iso(1, 14), 300, model="claude-haiku-5-5", isSidechain=True),
        assistant("f", iso(40, 12), 999999),                    # 窗口外
        assistant(None, iso(29, 12), 40, model="claude-sonnet-5-5"),  # 没有请求 id，每行各算一次
        assistant(None, iso(29, 12, 5), 40, model="claude-sonnet-5-5"),
        assistant("x", iso(0, 3), 50, model="glm-5.4"),
    ) + b'{"type":"assistant","message":{"id":"h"')            # 半行
    write(claude / "proj/sub/c.jsonl", lines(
        assistant("x", iso(0, 3), 50, model="glm-5.4"),        # 和上一个文件是同一次请求
        assistant("i", iso(0, 4), 111, model="claude-haiku-5-5"),
    ))
    write(claude / "old/b.jsonl", lines(assistant("j", iso(1, 12), 777)), old)

    # Claude 桌面版的用量清单
    ledger = root / "ledger/org/usage-ledger"
    write(ledger / "2026-11-26.ndjson", lines(
        {"ts": millis(0, 1), "surface": "code", "models": {
            "claude-opus-5-5": {"inputTokens": 1000, "outputTokens": 200, "cacheReadTokens": 300,
                                "cacheWriteTokens": 50, "cacheWrite5mTokens": 50},
            "glm-5.4": {"inputTokens": 20, "outputTokens": 5}}},
        {"ts": millis(0, 1), "surface": "cowork", "models": {"sonnet": {"inputTokens": 999999}}},
        {"ts": millis(0, 1, 5), "surface": "code", "models": {"haiku": {"inputTokens": 0}}},
        {"ts": millis(29, 3), "surface": "code", "models": {
            "claude-sonnet-5-5": {"inputTokens": 777, "cacheWrite1hTokens": 777}}},
        {"ts": millis(40, 3), "surface": "code", "models": {"sonnet": {"inputTokens": 888}}},
    ) + b'{"v":1,"ts":1795')
    return db, codex, claude, [root / "ledger", root / "none"]


def by_lower(models):
    """模型名不分大小写地查：{小写模型名: {工具: {日期: [...]}}}"""
    return {name.lower(): table for name, table in models.items()}


def import_feishu():
    try:
        import feishu_link_preview
    except (ImportError, FileNotFoundError):
        raise unittest.SkipTest("需要项目的虚拟环境（lark_oapi）和 .env")
    return feishu_link_preview


class PureFunctions(unittest.TestCase):
    def test_window_is_beijing_days(self):
        now = datetime.datetime(2026, 11, 27, 23, 30, tzinfo=BJ).timestamp()
        first, since = server.window_start(7, now)
        expect = calendar.timegm(time.strptime("2026-11-21", "%Y-%m-%d")) // 86400
        self.assertEqual(date_of(first), "2026-11-21")
        self.assertEqual(since, expect * 86400 - server.TZ - 120)  # 窗口开始前 2 分钟

    def test_window_ends_at_beijing_midnight(self):
        def first_day(now):
            return date_of(server.window_start(7, now)[0])

        before = datetime.datetime(2026, 11, 27, 0, 0, 1, tzinfo=BJ).timestamp()
        after = datetime.datetime(2026, 11, 28, 0, 0, 0, tzinfo=BJ).timestamp()
        self.assertEqual(first_day(before), "2026-11-21")
        self.assertEqual(first_day(after), "2026-11-22")  # 过了午夜，窗口整体后移一天

    def test_utc_timestamp_lands_on_beijing_day(self):
        self.assertEqual(date_of(server.local_day("2026-11-26T16:00:00.000Z")), "2026-11-27")
        self.assertEqual(date_of(server.local_day("2026-11-26T15:59:59.999Z")), "2026-11-26")

    def test_summarize(self):
        d1, d0 = 20750, 20749
        items = [(d1, "a", 1, 10, 20, 30, 40), (d1, "b", 2, 1, 2, 3, 4), (d0, "a", 1, 100)]
        self.assertEqual(server.summarize(items, d1, split=True), {date_of(d1): [3, 11, 22, 33, 44]})
        self.assertEqual(server.summarize(items, d1), {date_of(d1): [3, 110]})  # 窗口外的那天不算

    def test_fmt_tokens(self):
        self.assertEqual(server.fmt_tokens(999.94), "999.9M")
        self.assertEqual(server.fmt_tokens(1000.0), "1.00B")
        self.assertEqual(server.fmt_tokens(1234.5), "1.23B")
        self.assertEqual(server.fmt_tokens(0.0), "0.0M")

    def test_today_total_m_skips_call_counts(self):
        usage = {"days": ["2026-11-26", "2026-11-27"], "usage": {
            "ZCode": {"2026-11-27": [5, 100, 200, 300, 400], "2026-11-26": [1, 9, 0, 0, 0]},
            "Codex": {"2026-11-26": [2, 1, 0, 0, 0]},
            "Claude Code": {},
        }}
        self.assertEqual(menubar.today_total_m(usage), 0.001)  # 只算最后一天：(100+200+300+400) / 1e6


class FakeDataMixin:
    """把三个来源都指到临时造出来的数据上"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="usage-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        db, codex, claude, ledgers = build_fake_usage(self.root, time.time())
        patcher = mock.patch.multiple(
            server, DB=db, CODEX=codex, CLAUDE=claude, CLAUDE_LEDGERS=ledgers,
            GIT_CACHE=self.root / "git-stats.json")  # 代码行数的缓存也放临时目录，不碰真的
        patcher.start()
        self.addCleanup(patcher.stop)
        # collect() 里的 SQL 用真实时钟，所以数据按真实的“今天”造；缓存每次从零开始
        for cache in (server._cache, server._usage_cache):
            cache.update({"ts": 0.0, "data": None})
            self.addCleanup(cache.update, {"ts": 0.0, "data": None})

    @staticmethod
    def by_day_model(items):
        """一条条用量 -> {(日期, 模型): [调用数, 非缓存输入, 缓存读, 缓存写, 输出]}，同一天同一模型的相加"""
        got = {}
        for day_no, model, calls, *usage in items:
            row = got.setdefault((date_of(day_no), model), [0] * 5)
            row[0] += calls
            for i, tokens in enumerate(usage, 1):
                row[i] += tokens
        return got


class DataTests(FakeDataMixin, unittest.TestCase):
    def test_zcode_reads_db_by_day_and_model(self):
        got = self.by_day_model(server.zcode_items(30))
        self.assertEqual(got, {
            (day(29), "GLM-5.3"): [1, 50, 0, 0, 10],
            (day(1), "glm-5.4"): [1, 100, 800, 100, 50],       # 23:59:59 算昨天
            (day(0), "GLM-5.4"): [1, 700 * BIG, 1500 * BIG, 300 * BIG, 100 * BIG],  # 去掉"提供方/"，输入扣掉缓存
            (day(0), ""): [1, 0, 0, 0, 0],                     # 没有模型名
        })

    def test_codex_reads_jsonl(self):
        first, since = server.window_start(7)
        got = self.by_day_model(server.codex_items(server.CODEX, first, since))
        self.assertEqual(got, {
            (day(1), "gpt-6.2-sol"): [1, 50, 800, 150, 100],   # 重复的行、另一个文件里同一次请求，都只算一次
            (day(1), ""): [1, 0, 5, 2, 0],                     # 前面没有 turn_context
            (day(0), "gpt-6.2-astra"): [1, 10, 0, 0, 5],       # 半行之后还能接着读
        })
        self.assertEqual({k: tuple(v) for k, v in server.codex_daily(7, split=True).items()}, {
            day(0): (1, 10, 0, 0, 5), day(1): (2, 50, 805, 152, 100)})

    def test_claude_cli_dedupes_by_message_id(self):
        first, since = server.window_start(30)  # 窗口放到 30 天，old/ 下的文件也读
        got = self.by_day_model(server.claude_cli_items(server.CLAUDE, first, since))
        self.assertEqual(got, {
            (day(1), "claude-opus-5-5"): [3, 1577, 800, 50, 200],  # 三行算一次；两行用量不同取大的
            (day(1), "claude-haiku-5-5"): [1, 300, 0, 0, 0],       # 子代理
            (day(29), "claude-sonnet-5-5"): [2, 80, 0, 0, 0],      # 没有 id 的每行各算一次
            (day(0), "glm-5.4"): [1, 50, 0, 0, 0],                 # 两个文件里是同一次请求
            (day(0), "claude-haiku-5-5"): [1, 111, 0, 0, 0],
        })
        # 近 7 天：old/b.jsonl 最后修改于窗口开始之前，里面日期在窗口内的记录也跳过
        first, since = server.window_start(7)
        got = self.by_day_model(server.claude_cli_items(server.CLAUDE, first, since))
        self.assertEqual(got[(day(1), "claude-opus-5-5")], [2, 800, 800, 50, 200])
        self.assertNotIn((day(29), "claude-sonnet-5-5"), got)  # 窗口外

    def test_claude_desktop_reads_ledgers(self):
        first, since = server.window_start(30)
        got = self.by_day_model(server.claude_desktop_items(server.CLAUDE_LEDGERS, first, since))
        self.assertEqual(got, {
            (day(0), "claude-opus-5-5"): [1, 1000, 300, 50, 200],  # 缓存写的细分不再加一遍
            (day(0), "glm-5.4"): [1, 20, 0, 0, 5],
            (day(29), "claude-sonnet-5-5"): [1, 777, 0, 0, 0],
        })

    def test_claude_daily_adds_cli_and_desktop(self):
        got = {k: tuple(v) for k, v in server.claude_daily(30, split=True).items()}
        self.assertEqual(got, {
            day(29): (3, 857, 0, 0, 0),
            day(1): (4, 1877, 800, 50, 200),  # 命令行版（含 old/b.jsonl 那一条）+ 桌面版
            day(0): (4, 1181, 300, 50, 205),
        })

    def test_usage_by_tool(self):
        usage = server.collect_usage(30)
        self.assertEqual((len(usage["days"]), usage["days"][-1], usage["tools"]),
                         (30, day(0), ["ZCode", "Codex", "Claude Code"]))
        self.assertEqual(usage["days"], sorted(usage["days"]))
        self.assertEqual(usage["usage"]["ZCode"][day(0)],
                         [2, 700 * BIG, 1500 * BIG, 300 * BIG, 100 * BIG])
        self.assertEqual(usage["usage"]["Codex"][day(1)], [3, 827, 805, 152, 100])
        self.assertEqual(usage["usage"]["Claude Code"][day(0)], [4, 1181, 300, 50, 205])

    def test_usage_by_model(self):
        models = by_lower(server.collect_usage(30)["models"])
        # 写法不同的同一个模型归到一起，模型下面再按工具分
        self.assertEqual(models["glm-5.4"], {
            "ZCode": {day(1): [1, 100, 800, 100, 50],
                      day(0): [1, 700 * BIG, 1500 * BIG, 300 * BIG, 100 * BIG]},
            "Claude Code": {day(0): [2, 70, 0, 0, 5]},
        })
        self.assertEqual(models["(未知)"], {"ZCode": {day(0): [1, 0, 0, 0, 0]},
                                            "Codex": {day(1): [2, 777, 5, 2, 0]}})
        self.assertEqual(models["gpt-6.2-astra"], {"Codex": {day(0): [1, 10, 0, 0, 5]}})
        self.assertEqual(sorted(models), sorted([
            "glm-5.3", "glm-5.4", "(未知)", "gpt-6.2-sol", "gpt-6.2-astra", "claude-opus-5-5",
            "claude-haiku-5-5", "claude-sonnet-5-5"]))

    def test_model_totals_equal_tool_totals(self):
        usage = server.collect_usage(30)
        for tool in usage["tools"]:
            for date in usage["days"]:
                want = usage["usage"][tool].get(date, [0] * 5)
                got = [sum(model.get(tool, {}).get(date, [0] * 5)[i]
                           for model in usage["models"].values()) for i in range(5)]
                self.assertEqual(got, want, (tool, date))

    def test_card_total_equals_chart_total(self):
        with mock.patch.object(server, "git_daily", return_value={day(0): [2, 120, 30]}):
            card = server.get_data()
        # 签名卡取近 7 天；图表取 30 天、页面只看最近 7 天。这里用同一个 7 天窗口比
        # （造的 old/ 文件修改时间早于 7 天窗口，里面却有窗口内的日期，真实数据不会这样）
        usage = server.collect_usage(7)
        tokens = sum(sum(rows.get(date, ())[1:]) for rows in usage["usage"].values()
                     for date in usage["days"])
        self.assertEqual(card["week"]["reqs"], 13)
        self.assertEqual(card["week"]["total_m"], round(tokens / 1e6, 1))
        self.assertEqual((card["week"]["commits"], card["week"]["add"], card["week"]["del"]), (2, 120, 30))

    def test_chart_version_follows_the_page_file(self):
        page = self.root / "chart.html"
        one, two = b"<html>one</html>", b"<html>two!</html>"
        write(page, one, mtime=1_000_000)
        with mock.patch.object(server, "CHART", page):
            self.assertEqual(server.chart_version(), f"1000000-{len(one)}")
            write(page, two, mtime=1_000_000)  # 只改内容、修改时间不变，版本号也要变
            self.assertEqual(server.chart_version(), f"1000000-{len(two)}")
        with mock.patch.object(server, "CHART", self.root / "missing.html"):
            self.assertEqual(server.chart_version(), "")

    def test_git_stats_are_cached_for_half_an_hour(self):
        calls = []

        def compute(days):
            calls.append(days)
            return {"2026-11-27": [1, 10, 2]}

        now = time.time()
        with mock.patch.object(server, "git_daily_now", side_effect=compute):
            self.assertEqual(server.git_daily(7, now=now), {"2026-11-27": [1, 10, 2]})
            server.git_daily(7, now=now + 60).clear()  # 返回的是副本，清空它弄不坏缓存
            self.assertEqual(server.git_daily(7, now=now + 120), {"2026-11-27": [1, 10, 2]})
            self.assertEqual(calls, [7])  # 半小时之内没有再跑 git
            server.git_daily(7, now=now + server.GIT_CACHE_TTL + 1)  # 过了半小时才重算
            self.assertEqual(calls, [7, 7])
            server.git_daily(30, now=now + server.GIT_CACHE_TTL + 2)  # 天数不一样，另算
            self.assertEqual(calls, [7, 7, 30])
        self.assertEqual(json.loads(server.GIT_CACHE.read_text())["days"], 30)
        server.GIT_CACHE.write_text("坏掉的缓存")  # 缓存读不出来就当没有，照常现算
        with mock.patch.object(server, "git_daily_now", side_effect=compute):
            self.assertEqual(server.git_daily(7, now=now + server.GIT_CACHE_TTL + 3),
                             {"2026-11-27": [1, 10, 2]})
        self.assertEqual(calls, [7, 7, 30, 7])

    def test_usage_data_is_served_stale_while_refreshing(self):
        first = server.usage_daily()
        self.assertFalse(first["stale"])  # 刚启动手里没缓存，只能现算
        calls = []
        real = server.collect_usage

        def counting(days, now=None):
            calls.append(days)
            return real(days, now)

        with mock.patch.object(server, "collect_usage", side_effect=counting):
            same = server.usage_daily()
            self.assertEqual(calls, [])  # 没过期：直接给缓存，不重算
            self.assertEqual(same["usage"], first["usage"])
            self.assertFalse(same["stale"])
            server._usage_cache["ts"] = time.time() - server.CACHE_TTL - 1  # 让它过期
            started = time.perf_counter()
            stale = server.usage_daily()
            self.assertLess(time.perf_counter() - started, 0.2)  # 不等人，旧数立刻给
            self.assertTrue(stale["stale"])
            self.assertEqual(stale["usage"], first["usage"])
            for _ in range(500):  # 等后台线程算完
                if calls and not server._usage_cache["refreshing"]:
                    break
                time.sleep(0.01)
            self.assertEqual(calls, [server.USAGE_DAYS])
            fresh = server.usage_daily()
        self.assertFalse(fresh["stale"])

    def test_feishu_title_is_english_and_matches_card(self):
        feishu = import_feishu()
        with mock.patch.object(server, "git_daily", return_value={day(0): [2, 120, 30]}):
            title = feishu.on_url_preview(None).inline.i18n_title
        self.assertEqual(title["zh_cn"], "Last 7 days: 2.60B tokens · code +120/-30 lines")
        self.assertEqual(title["en_us"], title["zh_cn"])
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", title["zh_cn"]))

    def test_menubar_opens_chart_on_left_click(self):
        # fetch mock 成失败：走本地兜底，用上面造的假数据算出 2.60B，不碰真服务
        with mock.patch.object(menubar, "fetch_usage", side_effect=OSError("服务没起")), \
                mock.patch.object(server, "git_daily", return_value={day(0): [2, 120, 30]}):
            out = menubar.build()
        title = out[0]
        self.assertTrue(title.startswith(":bolt.fill: 2.60B | "), title)  # 今天三个工具之和
        # 792 是整个浮层的高度，减去 SwiftBar 的 32 像素标题栏，网页正好是页面设计的 760 高
        for param in ("href=http://127.0.0.1:8787/chart", "webview=true", "webvieww=1280", "webviewh=792"):
            self.assertIn(param, title)
        # 图表里已有的数字，菜单里不再重复一遍
        self.assertEqual([x for x in out[1:] if x.startswith(
            ("用量图表", "今日", "昨日", "近 7 天", "来源", "按天", "按模型"))], [])
        # 菜单里留下的是图表里没有的
        session = next(x for x in out if x.startswith("--1. 2.60B"))
        self.assertEqual(session.count("|"), 1)  # 标题里的竖线已被换掉，只剩参数分隔符
        self.assertIn("改签名卡 / 大小显示", session)
        self.assertIn("代码近 7 天  +120 / -30 行 · 2 次提交", out)
        self.assertIn("在浏览器里打开图表 | href=http://127.0.0.1:8787/chart", out)
        self.assertIn("刷新 | refresh=true", out)
        self.assertNotIn("面板", "\n".join(out))  # 网页面板去掉了

    def test_menubar_prefers_chart_server_cache(self):
        # 服务在跑：今日数和“更新于”直接来自 /data.json，不再自己算
        fake = {"days": [day(1), day(0)],
                "usage": {"ZCode": {day(0): [2, 20 * BIG, 30 * BIG, 40 * BIG, 10 * BIG]}},
                "updated": "2026-11-29 16:51:32"}
        with mock.patch.object(menubar, "fetch_usage", return_value=fake):
            out = menubar.build()
        self.assertTrue(out[0].startswith(":bolt.fill: 100.0M | "), out[0])  # (20+30+40+10) * 1M
        self.assertIn("左键看图表 · 更新于 16:51", out[2])  # 取的是数据算出来的时刻，不是脚本运行时刻

    def test_menubar_fallback_when_updated_missing(self):
        # 本地兜底的数据没有 updated 字段，退回脚本运行时刻，也不该报错
        fake = {"days": [day(0)], "usage": {"Codex": {day(0): [1, 5 * BIG, 0, 0, 0]}}}
        with mock.patch.object(menubar, "fetch_usage", return_value=fake):
            out = menubar.build()
        self.assertTrue(out[0].startswith(":bolt.fill: 5.0M | "), out[0])
        self.assertRegex(out[2], r"左键看图表 · 更新于 \d{2}:\d{2}")

    def test_code_week_matches_card(self):
        # 第 7 天前那一天的数在“近 7×24 小时”里，但不在“今天和前 6 个自然日”里，两边都不该算
        stats = {day(0): [2, 120, 30], day(1): [1, 10, 5], day(7): [9, 999, 999]}
        with mock.patch.object(server, "git_daily", return_value=stats):
            self.assertEqual(server.week_code(), (3, 130, 35))
            card = server.get_data()
        self.assertEqual((card["week"]["commits"], card["week"]["add"], card["week"]["del"]),
                         (3, 130, 35))

    def test_menubar_keeps_chart_when_data_fails(self):
        read_fd, write_fd = os.pipe()
        try:
            with os.fdopen(write_fd, "w", encoding="utf-8") as fake_out, redirect_stdout(fake_out):
                with mock.patch.object(menubar, "build", side_effect=RuntimeError("boom")):
                    menubar.main()
            first = os.read(read_fd, 65536).decode("utf-8").splitlines()[0]
        finally:
            os.close(read_fd)
        self.assertIn("读取失败", first)
        self.assertIn("webview=true", first)


class HttpTests(FakeDataMixin, unittest.TestCase):
    """服务跑在临时端口上，只听 127.0.0.1"""

    def setUp(self):
        super().setUp()
        git = mock.patch.object(server, "git_daily", return_value={})
        git.start()
        self.addCleanup(git.stop)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.port = self.srv.server_address[1]
        # 不走系统代理，直连本机
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path):
        try:
            with self.opener.open(f"http://127.0.0.1:{self.port}{path}", timeout=30) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, "", e.read()

    def test_data_json_has_models(self):
        status, ctype, body = self.get("/data.json")
        data = json.loads(body)
        self.assertEqual((status, "json" in ctype), (200, True))
        self.assertEqual((len(data["days"]), data["tools"]), (30, ["ZCode", "Codex", "Claude Code"]))
        self.assertIn("updated", data)
        self.assertTrue(data["chart_version"])  # 页面靠它判断 chart.html 变没变
        self.assertFalse(data["stale"])  # 第一次是现算的，不是旧数
        self.assertNotIn("computed", data)  # 内部字段，只用来生成 updated
        self.assertEqual(data["models"]["glm-5.4"]["ZCode"][day(1)], [1, 100, 800, 100, 50])

    def test_chart_page_and_script(self):
        status, ctype, body = self.get("/chart")
        self.assertEqual((status, "html" in ctype), (200, True))
        self.assertIn(b"/static/echarts.min.js", body)
        status, ctype, body = self.get("/static/echarts.min.js")
        self.assertEqual((status, "javascript" in ctype, len(body) > 900_000), (200, True, True))

    def test_root_redirects_to_chart(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:  # 不跟着跳转，看的是第一跳
            conn.request("GET", "/")
            resp = conn.getresponse()
            self.assertEqual((resp.status, resp.getheader("Location")), (302, "/chart"))
        finally:
            conn.close()
        status, ctype, body = self.get("/")  # 跟着跳过去就是图表页
        self.assertEqual((status, b"/static/echarts.min.js" in body), (200, True))

    def test_unknown_and_escaping_paths_are_rejected(self):
        for path in ("/nope", "/static/nope.js", "/static/../server.py",
                     "/static/%2e%2e/server.py", "/static/..%2fserver.py"):
            with self.subTest(path=path):
                status, _, body = self.get(path)
                self.assertEqual(status, 404)
                self.assertNotIn(b"PORT = 8787", body)

    def request(self, path, headers=None):
        """不跟着跳转、不替我们处理 304 的一次原始请求：返回 (状态码, 响应头, 正文)"""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_static_files_can_live_in_the_browser_cache(self):
        status, headers, body = self.request("/static/echarts.min.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "max-age=86400")
        self.assertIn("GMT", headers["Last-Modified"])
        # 浮层每次打开都重新加载页面，浏览器带着上次的时间来问，没变就不重发 1.1MB
        status, again, body = self.request("/static/echarts.min.js",
                                           {"If-Modified-Since": headers["Last-Modified"]})
        self.assertEqual((status, body), (304, b""))
        status, _, body = self.request("/static/echarts.min.js", {"If-Modified-Since": "not a date"})
        self.assertEqual((status, len(body) > 900_000), (200, True))  # 问得不对就照常发
        status, headers, _ = self.request("/chart")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-cache"))  # 页面本身每次都要确认一下
        status, _, _ = self.request("/chart", {"If-Modified-Since": headers["Last-Modified"]})
        self.assertEqual(status, 304)

    def test_chart_is_loopback_only(self):
        # 来源地址不是 127.0.0.1 的请求直接构造一个，不用真的从别的地址连进来
        for path in ("/chart", "/data.json", "/static/echarts.min.js"):
            with self.subTest(path=path):
                handler = object.__new__(server.Handler)
                handler.client_address = ("10.0.0.9", 50000)
                handler.path = path
                handler.refused = []
                handler.send_error = lambda code, message=None, explain=None: handler.refused.append(code)
                handler.serve_chart(path)
                self.assertEqual(handler.refused, [403])


if __name__ == "__main__":
    unittest.main()
