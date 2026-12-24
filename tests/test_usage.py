#!/usr/bin/env python3
"""用量统计的回归测试

在项目目录下跑（要用项目的虚拟环境；签名卡那一段还依赖 lark_oapi 和 .env）：
    .venv/bin/python -B -m unittest discover -s tests -v

不读本机真实的用量：用量库、Codex 和 Claude Code 的记录都是现造的临时文件，
日期按“今天”往前推算，机器的时区也先钉成北京时间，哪天跑、在哪个时区的机器上跑结果都一样。
网关额度那一段打的是测试里现起的假控制台，
控制台的登录态也放临时目录，不碰真的登录态，也不连外网。
"""
import base64
import calendar
import datetime
import http.client
import http.server
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

# 被测的 menubar.clock()、gateway.moment() 用机器本地时区判断「今天」，这里造的数据却是按北京时间算的
# （下面的 day()、moment()）。先把机器的时区钉成北京时间，两边才是同一天：GitHub 的 CI 跑在 UTC 的机器上，
# 不钉的话北京时间 0 点到 8 点之间跑，「更新于」带不带月日的那几条断言必挂（2026-12-25 踩过）
os.environ["TZ"] = "Asia/Shanghai"
time.tzset()

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import gateway  # noqa: E402
import menubar  # noqa: E402
import server  # noqa: E402
import skins  # noqa: E402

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


def jwt(exp, **extra):
    """长得像 accessToken 的字符串：JWT 的样子，第二段里写着过期时刻，签名随便

    refreshToken 也是这个样子，多一个生效时刻 nbf：jwt(过期时刻, nbf=生效时刻)。
    """
    def part(raw):
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    header = part(b'{"alg":"ES256"}')
    payload = part(json.dumps({"sub": "ou_test", "exp": exp, **extra}).encode())
    return f"{header}.{payload}.sig"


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


def make_skin(skin_id="test-ball", **changes):
    """在（测试里指到临时目录的）skins/ 下造一套带背景图的皮肤，目录名就是它的 id。
    changes 覆盖 skin.json 里的项"""
    spec = {
        "name": "测试 · 篮球", "icon": ":basketball:", "emoji": "🏀",
        "palette": {"light": {"--bg": "#ffffff"}, "dark": {"--bg": "#000000"}},
        "chart": {"ZCode": ["#aaaaaa", "#0000ff"], "Codex": ["#aa0000", "#550000"],
                  "Claude Code": ["#00aa00", "#005500"], "other": "#808080"},
        "bg": {"light": "bg-light.jpg"}, **changes,
    }
    folder = skins.SKINS / skin_id
    write(folder / "bg-light.jpg", b"\xff\xd8 fake jpeg")
    write(folder / "notes.txt", "目录里别的文件".encode())
    write(folder / "skin.json", json.dumps(spec, ensure_ascii=False).encode())
    return folder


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
        # 控制台的登录态和三个缓存文件（额度、按模型金额、可用性）也放临时目录：
        # 本机要是真的配过登录态，测试不能拿它去连外网，也不能读写真的缓存
        gate = mock.patch.multiple(
            gateway, SESSION=self.root / "gateway-session.json", CACHE=self.root / "gateway-quota.json",
            COST_CACHE=self.root / "gateway-cost.json", LIVE_CACHE=self.root / "gateway-live.json",
            LOCK=self.root / "gateway-session.lock")
        gate.start()
        self.addCleanup(gate.stop)
        # 皮肤也一样：皮肤目录指到临时目录里（没有，就只有「跟随系统」），选了哪套也记在临时目录。
        # 本机真的选过篮球的话，菜单栏标题的图标就不是闪电了，测试不能跟着变
        skin = mock.patch.multiple(skins, SKINS=self.root / "skins", CHOICE=self.root / "choice" / "skin.json")
        skin.start()
        self.addCleanup(skin.stop)
        # collect() 里的 SQL 用真实时钟，所以数据按真实的“今天”造；缓存每次从零开始
        for cache in (server._cache, server._usage_cache):
            cache.update({"ts": 0.0, "data": None})
            self.addCleanup(cache.update, {"ts": 0.0, "data": None})
        quota = server._quota  # 额度的后台查询状态也一样归零，不然上一条测试的“一分钟内不再查”会带过来
        quota.update({"tried": 0.0, "refreshing": False, "state": None, "reason": ""})
        self.addCleanup(quota.update, {"tried": 0.0, "refreshing": False, "state": None, "reason": ""})
        stats = server._stats  # 金额和可用性的后台查询状态，同上
        stats.update({"tried": 0.0, "refreshing": False, "state": None, "reason": ""})
        self.addCleanup(stats.update, {"tried": 0.0, "refreshing": False, "state": None, "reason": ""})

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

    def test_menubar_icon_follows_the_skin(self):
        # 图表页右上角选了哪套皮肤，菜单栏标题最前面的图标就换成那套的；默认那套还是闪电
        fake = {"days": [day(0)], "usage": {"Codex": {day(0): [1, 100 * BIG, 0, 0, 0]}}}
        make_skin(icon=":theatermasks:")
        skins.choose("test-ball")
        with mock.patch.object(menubar, "fetch_usage", return_value=fake):
            self.assertTrue(menubar.build()[0].startswith(":theatermasks: 100.0M | "))  # 数字、竖线、参数都不变
        with mock.patch.object(skins, "current", side_effect=OSError("读不到")), \
                mock.patch.object(menubar, "fetch_usage", return_value=fake):
            self.assertTrue(menubar.build()[0].startswith(":bolt.fill: 100.0M | "))  # 读不到就用默认的

    def quota_section(self, quota):
        """给了额度的状态，返回 (标题行, “GLM 网关额度”那一段的菜单行)

        今日数固定是 100.0M，控制台地址固定是 https://console.example.com（真实的在 .env 里，不写进仓库）
        """
        fake = {"days": [day(0)], "usage": {"Codex": {day(0): [1, 100 * BIG, 0, 0, 0]}}}
        with mock.patch.object(menubar, "fetch_usage", return_value=fake), \
                mock.patch.object(gateway, "BASE", "https://console.example.com"), \
                mock.patch.object(gateway, "current", return_value=quota):
            out = menubar.build()
        return out[0], out[3:out.index("今天最费 token 的会话 · ZCode") - 1]

    def test_menubar_has_no_quota_section_when_not_configured(self):
        title, section = self.quota_section({"state": "unconfigured", "reason": "还没有登录态"})
        self.assertTrue(title.startswith(":bolt.fill: 100.0M | "), title)
        self.assertEqual(section, [])

    def test_menubar_shows_gateway_quota(self):
        title, section = self.quota_section({"state": "ok", "remain": 239.25, "used": 209.58,
                                             "updated": f"{day(0)} 21:50:12"})
        self.assertTrue(title.startswith(":bolt.fill: 100.0M · $239.25 | "), title)  # 标题后面跟账面余额
        self.assertNotIn("color=", title)  # 余额够，图标不变红
        self.assertEqual(section, [
            "---", "GLM 网关额度 · 更新于 21:50",
            f"账面余额 {'$239.25':>9} | {menubar.MONO}",  # 金额右对齐，小数点才对得齐
            f"已用额度 {'$209.58':>9} | {menubar.MONO}",
            "打开控制台 | href=https://console.example.com/default/dashboard"])

    def test_menubar_marks_low_balance_red(self):
        quota = {"state": "ok", "remain": 12.5, "used": 1234.5, "updated": f"{day(1)} 23:59:59"}
        title, section = self.quota_section(quota)
        self.assertTrue(title.startswith(":bolt.fill: 100.0M · $12.50 | "), title)
        self.assertTrue(title.endswith(f"{menubar.CHART} {menubar.RED}"), title)  # 不足 $50，图标变红
        self.assertEqual(section[1], f"GLM 网关额度 · 更新于 {day(1)[5:]} 23:59")  # 不是今天的数带上月日
        self.assertEqual(section[2:4], [f"账面余额 {'$12.50':>9} | {menubar.MONO} {menubar.RED}",
                                         f"已用额度 {'$1,234.50':>9} | {menubar.MONO}"])  # 只有余额那行红

    def test_menubar_quota_when_stale_or_expired(self):
        link = "打开控制台 | href=https://console.example.com/default/dashboard"
        dim = f"{menubar.MONO} {menubar.DIM}"
        stale = {"state": "stale", "remain": 12.5, "used": 436.5, "updated": f"{day(0)} 09:05:00",
                 "reason": "连不上控制台"}
        title, section = self.quota_section(stale)
        self.assertTrue(title.startswith(":bolt.fill: 100.0M · $12.50 | "), title)
        self.assertNotIn("color=", title)  # 顶着的旧数不变红，哪怕它已经不足
        self.assertEqual(section, [
            "---", f"GLM 网关额度 · 没拿到新的（连不上控制台），下面是 09:05 的数 | {menubar.DIM}",
            f"账面余额 {'$12.50':>9} | {dim}", f"已用额度 {'$436.50':>9} | {dim}", link])
        title, section = self.quota_section({"state": "stale", "reason": "额度接口返回 HTTP 503"})
        self.assertTrue(title.startswith(":bolt.fill: 100.0M | "), title)  # 从没拿到过数，标题里就没有余额
        self.assertEqual(section, ["---", f"GLM 网关额度 · 暂时拿不到（额度接口返回 HTTP 503） | {menubar.DIM}",
                                   link])
        title, section = self.quota_section({"state": "expired", "reason": "续期被拒（HTTP 401）"})
        self.assertTrue(title.startswith(":bolt.fill: 100.0M | "), title)
        self.assertEqual(section, ["---", f"GLM 网关额度 · 登录态失效，按 README 重新登录 | {menubar.RED}",
                                   link])

    def test_menubar_survives_a_crash_in_the_gateway_part(self):
        with mock.patch.object(menubar, "fetch_usage", return_value={"days": [day(0)], "usage": {}}), \
                mock.patch.object(gateway, "current", side_effect=RuntimeError("boom")):
            out = menubar.build()  # 额度那块出什么岔子都不能把图标带倒
        self.assertTrue(out[0].startswith(":bolt.fill: 0.0M | "), out[0])
        self.assertIn("刷新 | refresh=true", out)

    def live_section(self, stats):
        """给了 gateway.stats() 的结果，返回（标题行, “模型可用性”那一段的菜单行）

        今日数固定是 100.0M；测试里没有登录态，额度那一段是空的，切片正好只剩可用性
        """
        fake = {"days": [day(0)], "usage": {"Codex": {day(0): [1, 100 * BIG, 0, 0, 0]}}}
        with mock.patch.object(menubar, "fetch_usage", return_value=fake), \
                mock.patch.object(gateway, "stats", return_value=stats):
            out = menubar.build()
        return out[0], out[3:out.index("今天最费 token 的会话 · ZCode") - 1]

    def test_menubar_has_no_availability_section_when_not_configured(self):
        _, section = self.live_section({"state": "unconfigured", "cost": None, "live": None,
                                        "reason": "还没有登录态"})
        self.assertEqual(section, [])
        _, section = self.live_section({"state": "stale", "cost": None, "live": None,
                                        "reason": "连不上控制台"})
        self.assertEqual(section, [])  # 从没拿到过可用性，这一段整个不出现

    def test_menubar_shows_availability(self):
        live = {"state": "ok", "updated": f"{day(0)} 21:50:12",
                "models": {"claude-opus-5-6": {"m5": 0.5, "m60": None},
                           "gpt-6.3-astra-azure": {"m5": 1.0, "m60": 0.9}}}
        title, section = self.live_section({"state": "ok", "reason": "", "cost": None, "live": live})
        self.assertTrue(title.startswith(":bolt.fill: 100.0M | "), title)
        self.assertEqual(section, [
            "---", "模型可用性 · 近 5 分钟 / 近 60 分钟 · 更新于 21:50",
            f"{'claude-opus-5-6':<24}{gateway.avail_text(0.5)} {gateway.avail_text(None)}"
            f" | {menubar.MONO} {menubar.RED}",  # 近 5 分钟低于 75%，整行标红
            f"{'gpt-6.3-astra-azure':<24}{gateway.avail_text(1.0)} {gateway.avail_text(0.9)} | {menubar.MONO}"])

    def test_menubar_availability_when_stale(self):
        # 顶着旧数：整段变灰，抬头写明原因和数是几点的，哪怕数值低也不标红
        live = {"state": "stale", "updated": f"{day(1)} 09:05:00",
                "models": {"claude-opus-5-6": {"m5": 0.1, "m60": None}}}
        _, section = self.live_section({"state": "stale", "cost": None, "live": live,
                                        "reason": "连不上控制台"})
        self.assertEqual(section, [
            "---",
            f"模型可用性 · 没拿到新的（连不上控制台），下面是 {day(1)[5:]} 09:05 的数 | {menubar.DIM}",
            f"{'claude-opus-5-6':<24}{gateway.avail_text(0.1)} {gateway.avail_text(None)}"
            f" | {menubar.MONO} {menubar.DIM}"])

    def test_menubar_survives_a_crash_in_the_stats_part(self):
        fake = {"days": [day(0)], "usage": {"Codex": {day(0): [1, 100 * BIG, 0, 0, 0]}}}
        with mock.patch.object(menubar, "fetch_usage", return_value=fake), \
                mock.patch.object(gateway, "stats", side_effect=RuntimeError("boom")):
            out = menubar.build()  # 可用性那块出什么岔子都不能把图标带倒
        self.assertTrue(out[0].startswith(":bolt.fill: 100.0M | "), out[0])
        self.assertIn("刷新 | refresh=true", out)
        self.assertNotIn("模型可用性", "\n".join(out))
        bad = {"state": "ok", "live": {"models": "坏的", "updated": "x"}}  # live 的内容认不出来
        with mock.patch.object(menubar, "fetch_usage", return_value=fake), \
                mock.patch.object(gateway, "stats", return_value=bad):
            out = menubar.build()
        self.assertTrue(out[0].startswith(":bolt.fill: 100.0M | "), out[0])
        self.assertIn("刷新 | refresh=true", out)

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


Fake = types.SimpleNamespace(  # 假平台的共享状态，下面两台假主机都用它
    valid=("", ""),  # 眼下有效的一对 (accessToken, refreshToken)
    seen=[],  # 收到的请求：(路径, Authorization 头, 请求体)
    issued=10,  # 发出去的第几对，只用来起名
    reject_quota=False,  # 为真时额度接口对谁都回 401
    summary=None,  # 不为空时额度接口原样返回它
    today=None,  # 不为空时按天用量接口原样返回它
    today_fail=0,  # 不为 0 时按天用量接口回这个状态码
    requests=None,  # 不为空时可用性接口按 Fake.requests[windowMinutes] 原样返回
    requests_fail=0,  # 不为 0 时可用性接口回这个状态码
    rollup=None,  # 不为空时金额接口回 Fake.rollup(请求体)
    rollup_fail=0,  # 不为 0 时金额接口回这个状态码
    reject_stats=False,  # 为真时可用性和金额两个接口对谁都回 401
    refresh_reply=None,  # 不为空时换登录态接口回它，不给正常的那一对
    refresh_delay=0)  # 换登录态前先睡这么久，测锁用

# 按天用量接口正常的回答：今天这一桶用了 $12.34
TODAY = {"points": [{"time": "2026-11-30T16:00:00+00:00", "usedQuota": "12340000000", "requestCount": "372"}]}

# 可用性接口正常的回答（windowMinutes 是窗口）：近 5 分钟里 opus 和 azure 有请求（azure 全成），
# 近 60 分钟里只有 opus；窗口里没有请求的模型真接口不返回。金额以十亿分之一美元的整数字符串计数
REQUESTS = {
    5: {"windowMinutes": 5, "perModel": [
        {"model": "claude-opus-5-6", "availability": 0.5, "avgSentMs": 1, "avgTtfbMs": 2, "avgTotalMs": 3},
        {"model": "gpt-6.3-astra-azure", "availability": 1}]},
    60: {"windowMinutes": 60, "perModel": [{"model": "claude-opus-5-6", "availability": 0.25}]},
}
# 按模型金额接口正常的回答：azure 今天 $12.34（372 次、失败 3 次），openai 的键带着大小写和空格
ROLLUP = {"rows": [
    {"key": "gpt-6.3-astra-azure", "usedQuota": "12340000000", "promptTokens": "1", "completionTokens": "2",
     "requestCount": "372", "failedCount": "3"},
    {"key": "GPT-6.3-Astra-OpenAI ", "usedQuota": "500000000", "requestCount": "10", "failedCount": "0"}],
    "total": {}}


def timeseries_body():
    """gateway 查今天的用量时发的请求体：今天这个自然日（北京时间），止于明天 0 点、不含在内"""
    start, end = gateway.today_range()
    return {"filter": {"groups": ["default"], "start": start, "end": end},
            "bucket": "UsageBucketDay", "groupBy": "UsageDimensionUnset"}


class FakePlatform(http.server.BaseHTTPRequestHandler):
    """假的 GLM 平台，只会三个 POST：换登录态、查额度、查按天的用量

    真的平台是两台主机：额度和用量接口在控制台（网关）那台，换登录态在登录服务那台。
    这里相应起两个端口，各答各的（见子类的 allowed），请求发错
    机器回 404，所以两个基地址写反了会在这里露馅（2026-11-29 真踩过）。状态都在 Fake 里：
    每换一次发一对新的 refreshToken，旧的作废。
    """
    allowed = ()

    def do_POST(self):
        if self.path not in self.allowed:
            self.reply(404, {"error": "not found"})
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        auth = self.headers.get("Authorization")
        payload = json.loads(body or b"null")
        Fake.seen.append((self.path, auth, payload))
        token = (auth or "").replace("Bearer ", "", 1)
        if self.path == "/api/v3/user/refresh":
            time.sleep(Fake.refresh_delay)
            if token != Fake.valid[1]:
                self.reply(401, {"code": 401, "reason": "Unauthorized", "message": "Authorization failed"})
            elif Fake.refresh_reply is not None:  # 测试指定了回复内容，那服务端这一对就不换
                self.reply(200, Fake.refresh_reply)
            else:
                Fake.issued += 1
                Fake.valid = (jwt(time.time() + 3600), f"r{Fake.issued}")
                self.reply(200, {"accessToken": Fake.valid[0], "refreshToken": Fake.valid[1]})
        elif self.path == "/api/v1/usage/quota-summary":
            if token == Fake.valid[0] and not Fake.reject_quota:
                self.reply(200, {"summary": Fake.summary if Fake.summary is not None else {
                    "remain": "239250000000", "totalRecharged": "449000000000", "totalUsed": "209580000000"}})
            else:
                self.reply(401, {"error": "Invalid signature"})
        elif self.path == "/api/v1/usage/timeseries":
            if Fake.today_fail:
                self.reply(Fake.today_fail, {"error": "boom"})
            elif token == Fake.valid[0] and not Fake.reject_quota:
                self.reply(200, TODAY if Fake.today is None else Fake.today)
            else:
                self.reply(401, {"error": "Invalid signature"})
        elif self.path == "/api/v1/stats/requests":
            if Fake.reject_stats or token != Fake.valid[0]:
                self.reply(401, {"error": "Invalid signature"})
            elif Fake.requests_fail:
                self.reply(Fake.requests_fail, {"error": "boom"})
            else:
                self.reply(200, REQUESTS[payload["windowMinutes"]] if Fake.requests is None
                           else Fake.requests[payload["windowMinutes"]])
        elif self.path == "/api/v1/stats/usage-rollup":
            if Fake.reject_stats or token != Fake.valid[0]:
                self.reply(401, {"error": "Invalid signature"})
            elif Fake.rollup_fail:
                self.reply(Fake.rollup_fail, {"error": "boom"})
            else:
                self.reply(200, ROLLUP if Fake.rollup is None else Fake.rollup(payload))

    def reply(self, status, data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # 静默访问日志
        pass


class FakeLoginApi(FakePlatform):
    allowed = ("/api/v3/user/refresh",)


class FakeQuotaApi(FakePlatform):
    allowed = ("/api/v1/usage/quota-summary", "/api/v1/usage/timeseries",
               "/api/v1/stats/requests", "/api/v1/stats/usage-rollup")


class GatewayTests(unittest.TestCase):
    """gateway.py 跟假平台打交道：登录态、缓存、锁都放临时目录"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="gateway-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        login = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLoginApi)
        quota = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeQuotaApi)
        for srv in (login, quota):
            # poll_interval 调小：默认 0.5 秒才看一眼该不该停，两台服务器每条测试收尾就白等一秒
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        for name, value in (("seen", []), ("issued", 10), ("reject_quota", False), ("summary", None),
                            ("today", None), ("today_fail", 0),
                            ("requests", None), ("requests_fail", 0),
                            ("rollup", None), ("rollup_fail", 0), ("reject_stats", False),
                            ("refresh_reply", None), ("refresh_delay", 0),
                            ("valid", (jwt(time.time() + 3600), "r1"))):
            setattr(Fake, name, value)
            self.addCleanup(setattr, Fake, name, value)  # 各项测试互不串台
        patcher = mock.patch.multiple(
            gateway, BASE=f"http://127.0.0.1:{quota.server_address[1]}",
            MANAGEMENT=f"http://127.0.0.1:{login.server_address[1]}",
            SESSION=self.root / "gateway-session.json", CACHE=self.root / "gateway-quota.json",
            COST_CACHE=self.root / "gateway-cost.json", LIVE_CACHE=self.root / "gateway-live.json",
            LOCK=self.root / "gateway-session.lock",
            OPENER=urllib.request.build_opener(urllib.request.ProxyHandler({})))  # 不走系统代理，直连本机
        patcher.start()
        self.addCleanup(patcher.stop)

    def sign_in(self, access=None, refresh="r1"):
        """往登录态文件里写一对令牌，不给 accessToken 就是眼下有效的那一个"""
        gateway.write_session({"accessToken": access or Fake.valid[0], "refreshToken": refresh})

    @staticmethod
    def paths():
        return [path for path, _, _ in Fake.seen]

    def closed_port(self):
        """要一个肯定没人监听的端口：开一个再关掉"""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def test_quota_reads_both_amounts_and_todays_spend(self):
        self.sign_in()
        got = gateway.current()
        self.assertEqual(got, {"state": "ok", "remain": 239.25, "used": 209.58, "today_used": 12.34,
                               "updated": got["updated"]})
        self.assertEqual([(p, a) for p, a, _ in Fake.seen], [
            ("/api/v1/usage/quota-summary", f"Bearer {Fake.valid[0]}"),
            ("/api/v1/usage/timeseries", f"Bearer {Fake.valid[0]}")])  # 同一个令牌，接着问今天的用量
        self.assertEqual(Fake.seen[0][2], {"group": "default"})
        self.assertEqual(Fake.seen[1][2], timeseries_body())
        # 拿到的数记进缓存（不含 state），断网时顶着用
        self.assertEqual(gateway.read_cache(), {key: got[key] for key in ("remain", "used", "today_used", "updated")})

    def test_today_is_the_beijing_calendar_day(self):
        # 和图表页一个口径：按北京时间归天。止是明天 0 点，不含在内，控制台前端也是这么算的
        midnight = datetime.datetime(2026, 12, 1, tzinfo=BJ)  # 北京时间 12-01 的 0 点
        self.assertEqual(gateway.today_range(midnight.timestamp() - 1),
                         ("2026-11-30T00:00:00+08:00", "2026-12-01T00:00:00+08:00"))  # 前一秒还是昨天
        self.assertEqual(gateway.today_range(midnight.timestamp()),
                         ("2026-12-01T00:00:00+08:00", "2026-12-02T00:00:00+08:00"))
        start, end = gateway.today_range()  # 不给时刻就是此刻所在的这一天
        self.assertEqual((datetime.datetime.fromisoformat(start).astimezone(BJ).strftime("%Y-%m-%d"),
                          datetime.datetime.fromisoformat(end).astimezone(BJ).strftime("%Y-%m-%d")),
                         (day(0), day(-1)))

    def test_todays_spend_is_the_day_bucket_sum(self):
        self.sign_in()
        Fake.today = {"points": [{"usedQuota": "1000000000"}, {"usedQuota": "250000000"}]}
        self.assertEqual(gateway.current()["today_used"], 1.25)
        Fake.today = {"points": []}  # 今天还没用过
        self.assertEqual(gateway.current()["today_used"], 0)

    def test_todays_spend_failing_does_not_hide_the_balance(self):
        # 余额已经拿到了才去问今天，它只是附加的：接口变了、超时、内容认不出来，都只是今天这个数
        # 不显示（None），不能让余额和已用额度跟着变灰，更不能把认不出来的数当成 0 美元显示出去
        self.sign_in()
        for reply, fail in ((None, 500), (None, 404),
                            ({"points": [{"usedQuota": "1.5"}]}, 0),   # 不是十亿分之一美元
                            ({"points": [{"usedQuota": 1.5}]}, 0),     # 小数：int() 会截成 1，当成 $0.01 就错了
                            ({"points": [{"usedQuota": None}]}, 0),    # 缺数
                            ({"points": [{"usedQuota": "100"}, 1.5]}, 0),  # 一桶认不出来，整个数就不用
                            ({"points": "x"}, 0), ({}, 0)):
            with self.subTest(reply=reply, fail=fail):
                Fake.today, Fake.today_fail = reply, fail
                got = gateway.current()
                self.assertEqual((got["state"], got["remain"], got["used"], got["today_used"]),
                                 ("ok", 239.25, 209.58, None))
                self.assertEqual(gateway.read_cache()["today_used"], None)

    def test_old_cache_without_todays_spend_still_works(self):
        # 加「今日已用」之前写的缓存没有这一项，照常读出来，今天这个数是 None
        gateway.CACHE.write_text(json.dumps({"remain": 1.5, "used": 2.5, "updated": "2026-11-29 22:50:50"}))
        self.assertEqual(gateway.read_cache(), {"remain": 1.5, "used": 2.5, "updated": "2026-11-29 22:50:50",
                                                "today_used": None})

    def test_expiring_token_is_refreshed_before_use(self):
        self.sign_in(access=jwt(time.time() + 30))  # 还有半分钟就过期
        got = gateway.current()
        self.assertEqual(got["state"], "ok")
        self.assertEqual([(p, a) for p, a, _ in Fake.seen], [
            ("/api/v3/user/refresh", "Bearer r1"),  # 先换
            ("/api/v1/usage/quota-summary", f"Bearer {Fake.valid[0]}"),  # 再拿新的去查
            ("/api/v1/usage/timeseries", f"Bearer {Fake.valid[0]}")])
        self.assertEqual(gateway.read_session(),  # 新的一对存回文件
                         {"accessToken": Fake.valid[0], "refreshToken": "r11"})

    def test_401_means_refresh_then_retry_once(self):
        self.sign_in(access=jwt(time.time() + 3600))  # 看着没过期，服务端已经不认了
        got = gateway.current()
        self.assertEqual(got["state"], "ok")
        self.assertEqual(self.paths(), ["/api/v1/usage/quota-summary", "/api/v3/user/refresh",
                                        "/api/v1/usage/quota-summary", "/api/v1/usage/timeseries"])

    def test_still_401_after_refresh_is_expired(self):
        self.sign_in()
        Fake.reject_quota = True
        got = gateway.current()
        self.assertEqual((got["state"], len(Fake.seen)), ("expired", 3))  # 查、换、再查，到此为止

    def test_rejected_refresh_is_expired(self):
        self.sign_in(access=jwt(time.time() - 10), refresh="r0")  # refreshToken 早被换掉了
        got = gateway.current()
        self.assertEqual(set(got), {"state", "reason"})
        self.assertEqual(got["state"], "expired")
        self.assertEqual(self.paths(), ["/api/v3/user/refresh"])  # 换都换不了，不去查了

    def test_refresh_too_early_is_stale_not_expired(self):
        # 真的 refreshToken 要到 accessToken 过期前半小时才生效（nbf），在那之前服务端一律拒。
        # 那不是登录态失效：不去问服务端，也不标红
        now = time.time()
        self.sign_in(access=jwt(now + 30), refresh=jwt(now + 30 * 86400, nbf=now + 1800))
        got = gateway.current()
        self.assertEqual((got["state"], got["reason"]), ("stale", "还没到换登录态的时间"))
        self.assertEqual(Fake.seen, [])  # 问都没问登录服务
        # 到了生效时间就能换了：accessToken 还剩一分钟，refreshToken 刚生效
        Fake.seen.clear()
        refresh = jwt(now + 30 * 86400, nbf=now - 1)
        Fake.valid = (jwt(now + 30), refresh)
        self.sign_in(access=Fake.valid[0], refresh=refresh)
        self.assertEqual(gateway.current()["state"], "ok")
        self.assertEqual(self.paths(), ["/api/v3/user/refresh", "/api/v1/usage/quota-summary",
                                        "/api/v1/usage/timeseries"])

    def test_login_past_30_days_is_expired_without_asking(self):
        self.sign_in(access=jwt(time.time() - 10), refresh=jwt(time.time() - 86400, nbf=1))
        got = gateway.current()
        self.assertEqual((got["state"], got["reason"]), ("expired", "登录态到期了（登录后 30 天），重新导入一次"))
        self.assertEqual(Fake.seen, [])

    def test_refresh_goes_to_the_login_service_not_the_gateway(self):
        # 续期接口只在登录服务那台上有。2026-11-29 把它发到网关那边，回的是 405
        self.sign_in(access=jwt(time.time() + 30))
        with mock.patch.object(gateway, "MANAGEMENT", gateway.BASE):
            got = gateway.current()
        self.assertEqual((got["state"], got["reason"]), ("stale", "续期失败（HTTP 404）"))

    def test_login_service_unreachable_is_stale_not_expired(self):
        # 登录服务是内网地址，不在公司网络里时连不上。这只说明这次换不了，回到网络里下次就好，不用重新登录
        self.sign_in(access=jwt(time.time() + 30))
        with mock.patch.object(gateway, "MANAGEMENT", f"http://127.0.0.1:{self.closed_port()}"):
            got = gateway.current()
        self.assertEqual((got["state"], got["reason"]), ("stale", "连不上登录服务"))
        self.assertEqual(self.paths(), [])

    def test_without_session_nothing_is_requested(self):
        self.assertEqual(gateway.current(), {"state": "unconfigured", "reason": "还没有登录态"})
        gateway.SESSION.write_text("坏掉的文件")  # 读不出来也当没配置
        self.assertEqual(gateway.current()["state"], "unconfigured")
        self.assertEqual(Fake.seen, [])

    def test_addresses_come_from_the_env_file(self):
        # 控制台和登录服务的地址不写死在仓库里，从 .env 读；环境变量里已有的优先；末尾的斜杠去掉
        env = self.root / "env"
        env.write_text("# 注释\n\nGATEWAY_URL = https://console.example.com/  \n"
                       "GATEWAY_MANAGEMENT_URL=https://login.example.com\n没有等号的行\n")
        with mock.patch.dict(os.environ):  # 退出时原样恢复
            for key in ("GATEWAY_URL", "GATEWAY_MANAGEMENT_URL"):
                os.environ.pop(key, None)  # 模块导入时从本机真实 .env 读进来的，不许影响这条测试
            gateway.load_env(env)
            self.assertEqual(gateway.addresses(),
                             ("https://console.example.com", "https://login.example.com"))
            os.environ["GATEWAY_URL"] = "https://from-shell.example.com/"
            gateway.load_env(env)  # 环境里已有的优先，再读一遍也不覆盖
            self.assertEqual(gateway.addresses(),
                             ("https://from-shell.example.com", "https://login.example.com"))
        gateway.load_env(self.root / "没有这个文件")  # 没配的人没有 .env，不报错

    def test_without_addresses_nothing_is_requested(self):
        # 登录态有了、地址没填（或者填得不像网址）：一样当没配置，不拿着它去发请求
        self.sign_in()
        for base, login in (("", ""), ("console.example.com", "https://login.example.com"),
                            ("https://console.example.com", "login.example.com/")):
            with self.subTest(base=base, login=login), mock.patch.multiple(gateway, BASE=base, MANAGEMENT=login):
                got = gateway.current()
                self.assertEqual(got["state"], "unconfigured")
                self.assertIn("GATEWAY_URL", got["reason"])
        self.assertEqual(Fake.seen, [])

    def test_offline_shows_the_last_numbers(self):
        self.sign_in()
        first = gateway.current()
        with mock.patch.object(gateway, "BASE", f"http://127.0.0.1:{self.closed_port()}"):
            got = gateway.current()
            self.assertEqual(got, {**first, "state": "stale", "reason": "连不上控制台"})
            gateway.CACHE.unlink()
            self.assertEqual(gateway.current(), {"state": "stale", "reason": "连不上控制台"})  # 从没拿到过就没有数

    def test_unreadable_amounts_are_stale_not_a_wrong_number(self):
        self.sign_in()
        for summary in ({"remain": "239.25", "totalUsed": "209.58"},  # 不是十亿分之一美元
                        {"remain": 239.25, "totalUsed": 209.58},    # 小数更不能当成 0 美元显示
                        {"totalUsed": "209580000000"}, {}):          # 缺字段、压根没有
            with self.subTest(summary=summary):
                Fake.summary = summary
                got = gateway.current()
                self.assertEqual((got["state"], got.get("remain")), ("stale", None))
                self.assertIn("认不出来", got["reason"])

    def test_odd_tokens_from_refresh_keep_the_old_ones(self):
        Fake.valid = (jwt(time.time() + 30), "r1")  # 眼下这一对还有效，但 accessToken 眼看要过期
        self.sign_in()
        Fake.refresh_reply = {"accessToken": 123}  # 服务端给的 accessToken 不是字符串，refreshToken 没给
        self.assertEqual(gateway.current()["state"], "ok")  # 还拿原来的那一对去查，照样查得到
        self.assertEqual(gateway.read_session(), {"accessToken": Fake.valid[0], "refreshToken": "r1"})

    def test_session_file_is_private(self):
        self.sign_in()
        self.assertEqual(stat.S_IMODE(gateway.SESSION.stat().st_mode), 0o600)  # 登录态代表本人的全部管理权限
        gateway.write_session({"accessToken": "a", "refreshToken": "r", "别的": 1})
        self.assertEqual(gateway.read_session(), {"accessToken": "a", "refreshToken": "r"})  # 只留这两个

    def test_refresh_takes_what_another_process_already_got(self):
        self.sign_in(access="a0")  # 手里是旧的
        fresh = {"accessToken": "a2", "refreshToken": "r2"}
        gateway.write_session(fresh)  # 等锁的工夫别的进程已经换好、写回去了
        self.assertEqual(gateway.refresh({"accessToken": "a0", "refreshToken": "r1"}), fresh)
        self.assertEqual(Fake.seen, [])  # 没去找服务端要第二遍

    def test_two_refreshes_at_once_ask_the_server_once(self):
        self.sign_in(access=jwt(time.time() + 30))
        Fake.refresh_delay = 0.3  # 第一个还在换，第二个就来了
        stale = gateway.read_session()
        results = []

        def refresh():
            try:
                results.append(gateway.refresh(stale))
            except Exception as e:  # noqa: BLE001  线程里的异常不会自己冒到测试里
                results.append(e)

        threads = [threading.Thread(target=refresh) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(self.paths(), ["/api/v3/user/refresh"])  # 只换了一次，旧的 refreshToken 没被用第二次
        self.assertEqual(results, [{"accessToken": Fake.valid[0], "refreshToken": "r11"}] * 2)
        self.assertEqual(gateway.read_session()["refreshToken"], "r11")

    def test_login_reads_clipboard_and_clears_it(self):
        token = jwt(time.time() + 3600)
        commands = []

        def fake_run(cmd, **_):
            commands.append(cmd[0])
            out = json.dumps({"accessToken": token, "refreshToken": "r9"}) if cmd[0] == "pbpaste" else ""
            return subprocess.CompletedProcess(cmd, 0, out, "")

        with mock.patch.object(gateway.subprocess, "run", side_effect=fake_run), redirect_stdout(io.StringIO()):
            gateway.login()
        self.assertEqual(gateway.read_session(), {"accessToken": token, "refreshToken": "r9"})
        self.assertEqual(commands, ["pbpaste", "pbcopy"])  # 存好就把剪贴板清掉，登录态不留在里面

    def test_login_refuses_anything_else(self):
        self.sign_in()
        before = gateway.SESSION.read_bytes()
        for raw in ("不是 JSON", '{"accessToken": "a"}', '{"accessToken": "", "refreshToken": "r"}'):
            with self.subTest(raw=raw), \
                    mock.patch.object(gateway.subprocess, "run",
                                      return_value=subprocess.CompletedProcess([], 0, raw, "")):
                with self.assertRaises(SystemExit):
                    gateway.login()
        self.assertEqual(gateway.SESSION.read_bytes(), before)  # 原来的登录态不动

    def test_cli_prints_numbers_or_the_reason(self):
        def run():
            out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")  # main() 要 reconfigure，StringIO 没有
            code = 0
            with redirect_stdout(out):
                try:
                    gateway.main()
                except SystemExit as e:
                    code = e.code
            out.flush()
            return code, out.buffer.getvalue().decode()

        self.sign_in()
        code, text = run()
        self.assertEqual(code, 0)
        # 更新于那一行后面还有可用性和金额两段（见下一条测试），这里只看额度自己的三行
        self.assertRegex(text, r"账面余额  \$239\.25\n已用额度  \$209\.58\n今日已用  \$12\.34\n"
                              r"更新于    \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\n")
        Fake.today_fail = 503  # 今天这个数拿不到：余额照常打印，今天那行写明拿不到
        code, text = run()
        self.assertEqual(code, 0)
        self.assertIn("今日已用  拿不到\n", text)
        gateway.SESSION.unlink()
        self.assertEqual(run(), (1, "还没有登录态\n"))

    def test_day_range_counts_back_from_today(self):
        midnight = datetime.datetime(2026, 12, 1, tzinfo=BJ)  # 北京时间 12-01 的 0 点
        self.assertEqual(gateway.day_range(7, midnight.timestamp()),
                         ("2026-11-25T00:00:00+08:00", "2026-12-02T00:00:00+08:00"))  # 今天和前面 6 天，止是明天 0 点
        self.assertEqual(gateway.day_range(1, midnight.timestamp() - 1),
                         ("2026-11-30T00:00:00+08:00", "2026-12-01T00:00:00+08:00"))  # 前一秒还是 11-30 那一天
        self.assertEqual(gateway.today_range(), gateway.day_range(1))  # 今天就是一天的窗口

    def test_stats_reads_availability_and_model_cost(self):
        self.sign_in()
        got = gateway.stats()
        self.assertEqual((got["state"], got["reason"]), ("ok", ""))
        # 窗口里没有请求的模型记成 None：5 分钟里只有 opus 和 azure 有，60 分钟里只有 opus
        self.assertEqual(got["live"]["models"], {
            "claude-opus-5-6": {"m5": 0.5, "m60": 0.25},
            "claude-sonnet-5-6": {"m5": None, "m60": None},
            "gpt-6.3-astra": {"m5": None, "m60": None},
            "gpt-6.3-astra-azure": {"m5": 1.0, "m60": None},
            "gpt-6.3-astra-openai": {"m5": None, "m60": None}})
        self.assertEqual(got["live"]["state"], "ok")
        self.assertEqual(got["cost"]["days"]["1"]["gpt-6.3-astra-azure"],
                         {"usd": 12.34, "requests": 372, "failed": 3})  # 十亿分之一美元的整数字符串换算成美元
        self.assertEqual(got["cost"]["days"]["1"]["gpt-6.3-astra-openai"],
                         {"usd": 0.5, "requests": 10, "failed": 0})  # 键转成小写、去掉首尾空格
        self.assertEqual(set(got["cost"]["days"]), {"1", "7", "30"})  # 今天、近 7 天、近 30 天各查一次
        # 可用性先查（它是实时的），金额在后
        self.assertEqual(self.paths(), ["/api/v1/stats/requests"] * 2 + ["/api/v1/stats/usage-rollup"] * 3)
        self.assertEqual([auth for _, auth, _ in Fake.seen], [f"Bearer {Fake.valid[0]}"] * 5)  # 同一个令牌
        self.assertEqual([body for path, _, body in Fake.seen if path == "/api/v1/stats/requests"], [
            {"windowMinutes": 5, "models": list(gateway.WATCH), "skipChannelStats": True, "group": "default"},
            {"windowMinutes": 60, "models": list(gateway.WATCH), "skipChannelStats": True, "group": "default"}])
        fields = {"groups": ["default"], "openIds": [], "tokens": [], "models": [], "channels": [],
                  "dimension": "model", "orderBy": "usedQuota", "limit": 500, "seriesRows": 0}
        self.assertEqual([body for path, _, body in Fake.seen if path == "/api/v1/stats/usage-rollup"],
                         [{"startTime": start, "endTime": end, **fields} for start, end in
                          (gateway.day_range(1), gateway.day_range(7), gateway.day_range(30))])
        # 拿到的数记进两个缓存，断网时顶着用
        self.assertEqual(set(gateway.read_cost()["days"]), {"1", "7", "30"})
        self.assertEqual(gateway.read_live()["models"]["claude-opus-5-6"], {"m5": 0.5, "m60": 0.25})

    def test_watched_models_come_from_the_env(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("WATCH_MODELS", None)  # 本机 .env 里读进来的，不许影响这条测试
            self.assertEqual(gateway.watched(), gateway.WATCH)  # 没设就是 gateway.WATCH 这五个
            os.environ["WATCH_MODELS"] = " a , b，c ,, "
            self.assertEqual(gateway.watched(), ("a", "b", "c"))  # 中英文逗号都认，空项丢掉

    def test_unreadable_availability_is_none_not_a_wrong_number(self):
        # 可用性不是 0~1 的小数（百分数、字符串、布尔、NaN、空）就当这个窗口里没有请求，
        # 宁可不出数也不能把 50 当成 5000% 显示出去
        self.sign_in()
        rows = [{"model": "claude-opus-5-6", "availability": 0.5},
                {"model": "gpt-6.3-astra-azure", "availability": 1}]
        for value in (50, "0.5", True, float("nan"), None):
            with self.subTest(value=value):
                gateway.LIVE_CACHE.unlink(missing_ok=True)  # 上一轮刚查过，删掉才会真的再查
                Fake.requests = {5: {"perModel": [dict(rows[0], availability=value), rows[1]]},
                                 60: {"perModel": [{"model": "claude-opus-5-6", "availability": 0.25}]}}
                got = gateway.stats()
                self.assertEqual(got["live"]["models"]["claude-opus-5-6"], {"m5": None, "m60": 0.25})
                self.assertEqual(got["live"]["models"]["gpt-6.3-astra-azure"], {"m5": 1.0, "m60": None})
                self.assertEqual(got["state"], "ok")
        # 缺 availability 字段也是这一行认不出来：只跳过这一行，别的模型照常（和金额那边一样是行级处理）
        gateway.LIVE_CACHE.unlink(missing_ok=True)
        Fake.requests = {5: {"perModel": [{"model": "claude-opus-5-6"}, rows[1]]},
                         60: {"perModel": [{"model": "claude-opus-5-6", "availability": 0.25}]}}
        got = gateway.stats()
        self.assertEqual(got["live"]["models"]["claude-opus-5-6"], {"m5": None, "m60": 0.25})
        self.assertEqual(got["live"]["models"]["gpt-6.3-astra-azure"], {"m5": 1.0, "m60": None})
        self.assertEqual(got["state"], "ok")
        # 有返回却一行都认不出来（比如控制台升级后改成了百分数）才是整块没拿到：不写缓存、标成 stale，
        # 不然页面上是一排“没有请求”，看不出接口变了
        gateway.LIVE_CACHE.unlink(missing_ok=True)
        Fake.requests = {5: {"perModel": [dict(rows[0], availability=50), dict(rows[1], availability=100)]},
                         60: {"perModel": [{"model": "claude-opus-5-6", "availability": 25}]}}
        got = gateway.stats()
        self.assertEqual((got["state"], got["live"]), ("stale", None))
        self.assertIn("认不出来", got["reason"])
        self.assertFalse(gateway.LIVE_CACHE.exists())

    def test_unreadable_cost_rows_are_skipped(self):
        # 一行金额认不出来就跳过这一行，那个模型不标金额，别的模型和别的天数不受牵连
        self.sign_in()
        Fake.rollup = lambda body: {"rows": [
            {"key": "bad-string", "usedQuota": "1.5", "requestCount": "1", "failedCount": "0"},   # 不是十亿分之一美元
            {"key": "bad-float", "usedQuota": 1.5, "requestCount": "1", "failedCount": "0"},      # 小数会被 int 截断
            {"key": "bad-null", "usedQuota": None, "requestCount": "1", "failedCount": "0"},      # 缺数
            {"key": "bad-missing", "usedQuota": "100"},                                           # 缺 requestCount
            {"key": "good", "usedQuota": "1000000000", "requestCount": "2", "failedCount": "0"}],
            "total": {}}
        got = gateway.stats()
        self.assertEqual(got["state"], "ok")
        for window in ("1", "7", "30"):
            self.assertEqual(got["cost"]["days"][window], {"good": {"usd": 1.0, "requests": 2, "failed": 0}})
        # 读得出来但都是 0（只有失败请求的行）是真的没用：不算金额，也不算认不出来
        gateway.COST_CACHE.unlink()  # 刚查过，删掉才会再查
        Fake.rollup = lambda body: {"rows": [
            {"key": "glm-5.3-flash", "usedQuota": "0", "requestCount": "0", "failedCount": "67"}], "total": {}}
        got = gateway.stats()
        self.assertEqual((got["state"], got["cost"]["days"]["1"]), ("ok", {}))
        # 有返回却一行都认不出来（控制台升级后字段改了名）才是整块没拿到：不能显示成“没有金额”
        gateway.COST_CACHE.unlink()
        Fake.rollup = lambda body: {"rows": [{"key": "good", "quota": "1000000000"}], "total": {}}
        got = gateway.stats()
        self.assertEqual((got["state"], got["cost"]), ("stale", None))
        self.assertIn("认不出来", got["reason"])
        self.assertFalse(gateway.COST_CACHE.exists())

    def test_stats_says_stale_when_it_cannot_be_recognized(self):
        # 接口返回的内容认不出来：那一部分不写缓存、当没拿到，另一部分照常
        self.sign_in()
        Fake.requests = {5: {"perModel": "x"}, 60: {"perModel": []}}  # perModel 不是列表
        got = gateway.stats()
        self.assertEqual(got["state"], "stale")
        self.assertIn("认不出来", got["reason"])
        self.assertIsNone(got["live"])
        self.assertFalse(gateway.LIVE_CACHE.exists())
        self.assertTrue(gateway.COST_CACHE.exists())  # 金额没受牵连
        Fake.requests = None
        gateway.COST_CACHE.unlink()  # 让金额也重查一遍
        Fake.rollup = lambda body: {"rows": "x", "total": {}}  # rows 不是列表
        got = gateway.stats()
        self.assertEqual(got["state"], "stale")
        self.assertIn("认不出来", got["reason"])
        self.assertIsNone(got["cost"])
        self.assertFalse(gateway.COST_CACHE.exists())
        self.assertTrue(gateway.LIVE_CACHE.exists())

    def test_stats_refreshes_only_what_is_outdated(self):
        self.sign_in()
        gateway.stats()
        self.assertEqual(len(Fake.seen), 5)  # 第一回两个缓存都过期：可用性两个、金额三个
        gateway.stats()
        self.assertEqual(len(Fake.seen), 5)  # 都在有效期内，一个请求都不发
        t = time.time()
        os.utime(gateway.LIVE_CACHE, (t - 61, t - 61))  # 只让可用性过期（有效期 30 秒）
        gateway.stats()
        self.assertEqual(self.paths()[-2:], ["/api/v1/stats/requests"] * 2)
        os.utime(gateway.COST_CACHE, (t - 601, t - 601))  # 只让金额过期（有效期 10 分钟，可用性上一轮刚查过）
        gateway.stats()
        self.assertEqual(self.paths()[-3:], ["/api/v1/stats/usage-rollup"] * 3)
        self.assertEqual(len(Fake.seen), 10)

    def test_stats_401_means_refresh_then_retry(self):
        self.sign_in(access=jwt(time.time() + 3600))  # 看着没过期，服务端不认
        got = gateway.stats()
        self.assertEqual(got["state"], "ok")
        self.assertEqual(self.paths(), ["/api/v1/stats/requests", "/api/v3/user/refresh",
                                        "/api/v1/stats/requests", "/api/v1/stats/requests",
                                        "/api/v1/stats/usage-rollup", "/api/v1/stats/usage-rollup",
                                        "/api/v1/stats/usage-rollup"])  # 换一次登录态，整个 run 从头再来
        self.assertEqual(gateway.read_session(),  # 新的一对存回文件
                         {"accessToken": Fake.valid[0], "refreshToken": "r11"})

    def test_still_401_on_stats_is_expired(self):
        self.sign_in()
        Fake.reject_stats = True
        got = gateway.stats()
        self.assertEqual(set(got), {"state", "cost", "live", "reason"})
        self.assertEqual(got["state"], "expired")
        self.assertIsNone(got["cost"])
        self.assertIsNone(got["live"])
        self.assertEqual(len(Fake.seen), 3)  # 查、换、再查，到此为止

    def test_stats_offline_shows_the_last_numbers(self):
        self.sign_in()
        first = gateway.stats()
        self.assertEqual(first["state"], "ok")
        t = time.time()
        for path in (gateway.COST_CACHE, gateway.LIVE_CACHE):  # 让两部分都过期，这次才会真的去查
            os.utime(path, (t - 601, t - 601))
        with mock.patch.object(gateway, "BASE", f"http://127.0.0.1:{self.closed_port()}"):
            got = gateway.stats()
            self.assertEqual((got["state"], got["reason"]), ("stale", "连不上控制台"))
            self.assertEqual(got["cost"], {**first["cost"], "state": "stale"})  # 顶着上一次的数
            self.assertEqual(got["live"], {**first["live"], "state": "stale"})
            gateway.COST_CACHE.unlink()
            gateway.LIVE_CACHE.unlink()
            got = gateway.stats()
            self.assertEqual(got["state"], "stale")
            self.assertIsNone(got["cost"])  # 从没拿到过就没有数
            self.assertIsNone(got["live"])

    def test_stats_without_configuration(self):
        self.assertEqual(gateway.stats(), {"state": "unconfigured", "cost": None, "live": None,
                                           "reason": "还没有登录态"})
        self.assertEqual(Fake.seen, [])
        self.sign_in()
        with mock.patch.multiple(gateway, BASE="console.example.com"):  # 地址不像网址，一样当没配置
            got = gateway.stats()
        self.assertEqual((got["state"], got["cost"], got["live"]), ("unconfigured", None, None))
        self.assertIn("GATEWAY_URL", got["reason"])
        self.assertEqual(Fake.seen, [])

    def test_stats_stop_when_the_console_is_too_slow(self):
        self.sign_in()
        with mock.patch.object(gateway, "BUDGET", 0.0):  # 一秒预算都不给，还没发请求就放弃
            got = gateway.stats()
        self.assertEqual((got["state"], got["reason"]), ("stale", "控制台太慢，没查完"))
        self.assertEqual(Fake.seen, [])

    def test_cli_prints_availability_and_cost(self):
        def run():
            out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")  # main() 要 reconfigure，StringIO 没有
            code = 0
            with redirect_stdout(out):
                try:
                    gateway.main()
                except SystemExit as e:
                    code = e.code
            out.flush()
            return code, out.buffer.getvalue().decode()

        self.sign_in()
        code, text = run()
        self.assertEqual(code, 0)
        self.assertRegex(text, r"更新于    \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\n"
                              r"模型可用性 · 近 5 分钟 / 近 60 分钟 · 更新于 \d{2}:\d{2}\n")
        lines = text.splitlines()
        self.assertIn(f"  {'claude-opus-5-6':<24}{gateway.avail_text(0.5)} {gateway.avail_text(0.25)}",
                      lines)  # 也就是 "  claude-opus-5-6          50.0%  25.0%"
        self.assertTrue(any(line.startswith("按模型金额（美元）") for line in lines), text)
        self.assertTrue(any("$12.34" in line for line in lines), text)
        t = time.time()
        os.utime(gateway.COST_CACHE, (t - 601, t - 601))  # 只让金额过期，这次才会再查
        Fake.rollup_fail = 500
        code, text = run()
        self.assertEqual(code, 0)  # 可用性和金额拿不到不影响退出码
        heading = next(line for line in text.splitlines() if line.startswith("按模型金额"))
        self.assertIn("没拿到新的", heading)  # 顶着的还是上一次的数，抬头写明
        self.assertIn("HTTP 500", heading)


class SkinTests(unittest.TestCase):
    """图表页的皮肤：skins/ 目录里每套一个文件夹，选了哪套记在 .cache/skin.json"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="skins-test-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = mock.patch.multiple(skins, SKINS=self.root / "skins", CHOICE=self.root / "choice" / "skin.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_without_any_skins_there_is_only_the_default(self):
        self.assertEqual([s["id"] for s in skins.load()], ["default"])
        self.assertEqual(skins.current()["icon"], ":bolt.fill:")  # 没选过
        skins.choose("default")
        self.assertEqual(skins.current()["id"], "default")  # 选了默认也记得住

    def test_each_folder_is_one_skin_and_order_sets_the_sequence(self):
        make_skin("zeta", order=30)
        make_skin("beta-ball", order=10, name="篮球", bg={"light": "bg-light.jpg", "dark": "bg-dark.png"})
        make_skin("alpha-no-order")  # 没写 order 的排在后面
        listing = skins.load()
        self.assertEqual([s["id"] for s in listing], ["default", "beta-ball", "zeta", "alpha-no-order"])
        skin = listing[1]
        self.assertEqual((skin["name"], skin["icon"], skin["emoji"], skin["mode"]),
                         ("篮球", ":basketball:", "🏀", "auto"))
        self.assertEqual(skin["bg"], {"light": "bg-light.jpg"})  # 只认 skin.json 点了名、而且真在的图
        self.assertEqual(skin["chart"]["ZCode"], ["#aaaaaa", "#0000ff"])
        self.assertEqual(skin["chart"]["other"], "#808080")
        self.assertEqual(skin["palette"], {"light": {"--bg": "#ffffff"}, "dark": {"--bg": "#000000"}})

    def test_broken_skins_are_skipped(self):
        make_skin("good-one")
        base = {"name": "x", "icon": ":x:", "emoji": "❌",
                "palette": {"light": {"--bg": "#ffffff"}, "dark": {"--bg": "#000000"}},
                "chart": {"ZCode": ["#aaaaaa", "#0000ff"], "Codex": ["#aa0000", "#550000"],
                          "Claude Code": ["#00aa00", "#005500"], "other": "#808080"}}
        broken = [  # (目录名, skin.json 的内容)。哪一项不对都整套跳过，不影响别的
            ("not-json", "{坏了"),
            ("not-object", [1, 2]),
            ("no-name", {k: v for k, v in base.items() if k != "name"}),
            ("blank-name", {**base, "name": "  "}),
            ("bad-mode", {**base, "mode": "blue"}),
            ("bad-order", {**base, "order": "1"}),
            ("no-light", {**base, "palette": {"dark": {"--bg": "#000000"}}}),  # 深浅跟着系统的两套都要有
            ("bad-variable", {**base, "palette": {"light": {"bg": "#ffffff"}, "dark": {"--bg": "#000000"}}}),
            ("short-shades", {**base, "chart": {**base["chart"], "Codex": ["#aa0000"]}}),  # 至少两个色
            ("bad-color", {**base, "chart": {**base["chart"], "other": "gray"}}),
            ("no-chart", {k: v for k, v in base.items() if k != "chart"}),
            ("bad-bg", {**base, "bg": ["bg-light.jpg"]}),
        ]
        for name, spec in broken:
            write(skins.SKINS / name / "skin.json", (spec if isinstance(spec, str) else json.dumps(spec)).encode())
        make_skin("Bad_Name")  # 目录名不合规：只能是小写字母、数字、连字符
        self.assertEqual([s["id"] for s in skins.load()], ["default", "good-one"])

    def test_dark_skin_needs_only_the_dark_palette(self):
        make_skin("night", mode="dark", palette={"dark": {"--bg": "#111111"}})
        self.assertEqual(skins.load()[1]["palette"], {"dark": {"--bg": "#111111"}})
        make_skin("night-without-dark", mode="dark", palette={"light": {"--bg": "#ffffff"}})
        self.assertEqual([s["id"] for s in skins.load()], ["default", "night"])

    def test_picture_that_is_not_there_means_no_background(self):
        make_skin("gone", bg={"light": "missing.jpg"})  # 写了，图不在
        make_skin("elsewhere", bg={"light": "sub/bg-light.jpg", "dark": "../evil.jpg"})  # 不在这个目录里
        make_skin("not-picture", bg={"light": "notes.txt"})  # 不是图片
        self.assertEqual([(s["id"], s["bg"]) for s in skins.load()[1:]],
                         [("elsewhere", {}), ("gone", {}), ("not-picture", {})])  # 皮肤照样能选，只是没有背景

    def test_choice_is_remembered_and_bad_ones_refused(self):
        make_skin("one", order=10)
        make_skin("two", order=20)
        self.assertEqual(skins.choose("two")["id"], "two")
        self.assertEqual(json.loads(skins.CHOICE.read_text(encoding="utf-8")), {"id": "two", "density": 43})  # 浓淡还是默认的
        self.assertEqual(skins.current()["id"], "two")
        for bad in ("three", ["two"]):  # 没有这套；id 不是字符串
            with self.assertRaises(ValueError):
                skins.choose(bad)
        self.assertEqual(skins.current()["id"], "two")  # 被拒的没动记录
        self.assertEqual([p.name for p in skins.CHOICE.parent.iterdir()], ["skin.json"])  # 没留下写一半的临时文件

    def test_density_is_saved_next_to_the_skin(self):
        make_skin("one")
        self.assertEqual(skins.saved(), {"id": "default", "density": 43})  # 没选过：浓淡是默认的
        self.assertEqual(skins.choose(density=80), {"id": "default", "density": 80})  # 只拖了滑杆，皮肤不变
        self.assertEqual(skins.choose("one", density=20), {"id": "one", "density": 20})  # 两样一起
        self.assertEqual(skins.saved(), {"id": "one", "density": 20})
        with self.assertRaises(ValueError):
            skins.choose()  # 什么都没改
        for bad in (-1, 101, "50", 1.5, True):  # 不是 0 到 100 的整数
            with self.subTest(density=bad), self.assertRaises(ValueError):
                skins.choose(density=bad)
        self.assertEqual(skins.saved(), {"id": "one", "density": 20})  # 被拒的没动记录

    def test_forgotten_or_broken_choice_falls_back_to_default(self):
        make_skin("one")
        skins.choose("one")
        shutil.rmtree(skins.SKINS / "one")  # 这套皮肤被删了
        self.assertEqual(skins.current()["id"], "default")
        for saved in ("{坏的", json.dumps({"id": 42}), json.dumps(["one"])):  # 记录坏了
            skins.CHOICE.write_text(saved, encoding="utf-8")
            self.assertEqual(skins.current()["id"], "default")
            self.assertEqual(skins.saved()["density"], 43)
        # 加浓淡之前记的只有 id；浓淡那一项写得不对
        for saved, want in (({"id": "one"}, 43), ({"id": "one", "density": "很浓"}, 43), ({"id": "one", "density": 5}, 5)):
            skins.CHOICE.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(skins.saved()["density"], want)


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

    def post(self, path, body, **headers):
        """发一次 POST，返回 (状态码, 正文)。headers 里可以带 Origin"""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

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
        self.assertIsNone(data["quota"])  # 没配控制台（测试里没有登录态）：额度这一块没有，也不发请求
        self.assertIsNone(data["stats"])  # 按模型的金额和可用性也一样没有，也不发请求
        self.assertFalse(data["stats_pending"])

    def test_chart_page_and_script(self):
        status, ctype, body = self.get("/chart")
        self.assertEqual((status, "html" in ctype), (200, True))
        self.assertIn(b"/static/echarts.min.js", body)
        self.assertIn(b"function quotaSpan", body)  # 合计行右端的控制台额度
        self.assertIn(b"function todayQuota", body)  # 今日卡片里的今日已用
        self.assertIn(b"function liveTable", body)  # 「今日」里的模型可用性那张表
        self.assertIn(b"function costOf", body)  # 排行和明细里按模型的金额
        self.assertIn(b"function applySkin", body)  # 皮肤：右上角的按钮轮换，颜色、背景、色阶跟着换
        self.assertIn(b'id="skin"', body)
        status, ctype, body = self.get("/static/echarts.min.js")
        self.assertEqual((status, "javascript" in ctype, len(body) > 900_000), (200, True, True))

    def test_skins_lists_folders_and_serves_their_pictures(self):
        make_skin("test-ball", bg={"light": "bg-light.jpg"})
        listing = json.loads(self.get("/skins")[2])
        self.assertEqual((listing["current"], listing["density"]), ("default", 43))
        self.assertEqual([(s["id"], s["name"], s["bg"]) for s in listing["skins"]],
                         [("default", "跟随系统", {}),
                          ("test-ball", "测试 · 篮球", {"light": "/skins/test-ball/bg-light.jpg"})])
        status, headers, body = self.request("/skins/test-ball/bg-light.jpg")
        self.assertEqual((status, headers["Content-Type"], body), (200, "image/jpeg", b"\xff\xd8 fake jpeg"))
        self.assertEqual(headers["Cache-Control"], "no-cache")  # 背景图可能被换掉，不让浏览器久存
        # 没换过的话带着时间来问，回 304 不重发（和 /chart、/static/ 同一个办法）
        status, _, body = self.request("/skins/test-ball/bg-light.jpg",
                                       {"If-Modified-Since": headers["Last-Modified"]})
        self.assertEqual((status, body), (304, b""))
        # 目录里的别的东西不给：配置文件、没点名的文件、别的皮肤、借路径往外走，都不发
        for path in ("/skins/test-ball/skin.json", "/skins/test-ball/notes.txt", "/skins/test-ball/",
                     "/skins/", "/skins/nope/bg-light.jpg", "/skins/test-ball/a/b.jpg",
                     "/skins/test-ball/..%2F..%2Fskin.json"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)

    def test_choosing_a_skin_is_only_for_this_page(self):
        # 别的网站也能往 127.0.0.1 发 POST，所以只认这个服务自己的页面发来的：Origin 得一字不差
        make_skin("test-ball")
        origin, other_host = f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"
        body = json.dumps({"id": "test-ball"}).encode()
        for headers in ({}, {"Origin": other_host}, {"Origin": "https://evil.example"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.post("/skin", body, **headers)[0], 403)
        self.assertEqual(skins.saved(), {"id": "default", "density": 43})  # 被拒的没动记录
        # 选一套、只拖滑杆、两样一起改
        for sent, want in (({"id": "test-ball"}, ("test-ball", 43)), ({"density": 80}, ("test-ball", 80)),
                           ({"id": "default", "density": 0}, ("default", 0))):
            with self.subTest(sent=sent):
                status, reply = self.post("/skin", json.dumps(sent).encode(), Origin=origin)
                self.assertEqual((status, json.loads(reply)), (200, {"current": want[0], "density": want[1]}))
        listing = json.loads(self.get("/skins")[2])
        self.assertEqual((listing["current"], listing["density"]), ("default", 0))  # 记住了
        for bad in (b"nope", b'{"id": "three"}', b"{}", b"[1]", b'{"id": ["test-ball"]}', b'{"id": "default", "bg": 5}',
                    b'{"density": 101}', b'{"density": "50"}', b"", b"x" * 300):
            with self.subTest(body=bad[:40]):
                self.assertEqual(self.post("/skin", bad, Origin=origin)[0], 400)  # 不是 json、没有这套、浓淡不对、太长
        self.assertEqual(skins.saved(), {"id": "default", "density": 0})  # 被拒的没动记录
        self.assertEqual(self.post("/data.json", body, Origin=origin)[0], 404)  # 收 POST 的只有 /skin

    def quota_payload(self, used, updated="2026-11-29 22:50:50"):
        return {"state": "ok", "remain": 230.58, "used": used, "updated": updated}

    def test_data_json_has_quota_from_the_gateway_cache(self):
        # 图表页的额度读的是 gateway 的缓存文件，图标脚本每 5 分钟查一次写的也是它，两边不用各查各的
        write(gateway.CACHE, json.dumps({"remain": 230.58, "used": 218.98, "today_used": 12.34,
                                         "updated": "2026-11-29 22:50:50"}).encode())
        with mock.patch.object(server, "_refresh_quota") as refresh:
            data = json.loads(self.get("/data.json")[2])
        self.assertEqual(data["quota"], {"remain": 230.58, "used": 218.98, "today_used": 12.34,
                                         "updated": "2026-11-29 22:50:50", "state": "ok"})
        self.assertFalse(data["stale"])
        refresh.assert_not_called()  # 缓存是刚写的，不用再查

    def test_data_json_tolerates_a_cache_from_before_todays_spend(self):
        # 加「今日已用」之前写的缓存没有这一项：余额和已用额度照常给，今天这个数是 null，页面那一行不显示
        write(gateway.CACHE, json.dumps({"remain": 230.58, "used": 218.98,
                                         "updated": "2026-11-29 22:50:50"}).encode())
        with mock.patch.object(server, "_refresh_quota"):
            quota = json.loads(self.get("/data.json")[2])["quota"]
        self.assertEqual(quota, {"remain": 230.58, "used": 218.98, "today_used": None,
                                 "updated": "2026-11-29 22:50:50", "state": "ok"})

    def test_data_json_refreshes_stale_quota_in_background(self):
        write(gateway.CACHE, json.dumps({"remain": 239.25, "used": 209.58,
                                         "updated": "2026-11-29 21:50:12"}).encode(), mtime=time.time() - 600)
        calls = []

        def current():  # 和真的 gateway.current() 一样：查到了就把缓存文件盖掉
            calls.append(1)
            result = self.quota_payload(218.98)
            write(gateway.CACHE, json.dumps({k: result[k] for k in ("remain", "used", "updated")}).encode())
            return result

        with mock.patch.object(gateway, "current", side_effect=current):
            data = json.loads(self.get("/data.json")[2])
            self.assertEqual((data["quota"]["used"], data["stale"]), (209.58, True))  # 旧数立刻给，同时标着“更新中”
            for _ in range(500):  # 等后台线程查完
                if calls and not server._quota["refreshing"]:
                    break
                time.sleep(0.01)
            data = json.loads(self.get("/data.json")[2])
            self.assertEqual((data["quota"]["used"], data["stale"]), (218.98, False))  # 页面 1.2 秒后再来取就是新的
            self.get("/data.json")
            self.assertEqual(calls, [1])  # 缓存新着，不再查

    def test_data_json_does_not_hammer_the_gateway_when_quota_stays_stale(self):
        # 一直拿不到新的（断网）：缓存始终是旧的，页面又每 1.2 秒来取一次，后台最多一分钟查一次
        write(gateway.CACHE, json.dumps({"remain": 239.25, "used": 209.58,
                                         "updated": "2026-11-29 21:50:12"}).encode(), mtime=time.time() - 600)
        refresh = mock.patch.object(server, "_refresh_quota", side_effect=lambda: server._quota.update(refreshing=False))
        with refresh as fake:
            first = json.loads(self.get("/data.json")[2])
            for _ in range(500):
                if not server._quota["refreshing"]:
                    break
                time.sleep(0.01)
            for _ in range(5):
                again = json.loads(self.get("/data.json")[2])
            self.assertEqual(fake.call_count, 1)
        self.assertEqual(first["quota"]["used"], 209.58)
        self.assertTrue(first["stale"])  # 正在查：页面会再来取
        self.assertFalse(again["stale"])  # 查过了还是旧的：不再让页面空转，显示的就是 21:50 的数
        self.assertEqual(again["quota"]["updated"], "2026-11-29 21:50:12")

    def test_data_json_hides_numbers_when_login_expired(self):
        write(gateway.CACHE, json.dumps({"remain": 239.25, "used": 209.58,
                                         "updated": "2026-11-29 21:50:12"}).encode())
        server._quota.update(state="expired", reason="续期被拒（HTTP 401）")
        with mock.patch.object(server, "_refresh_quota"):
            data = json.loads(self.get("/data.json")[2])
        self.assertEqual(data["quota"], {"state": "expired", "reason": "续期被拒（HTTP 401）"})

    def test_data_json_has_stats_from_the_gateway_cache(self):
        # 图表页读的是 gateway 的两个缓存文件，和额度一样：菜单栏图标查的时候会写，两边不用各查各的
        cost = {"days": {"1": {"gpt-x": {"usd": 1.5, "requests": 2, "failed": 0}}},
                "updated": "2026-12-23 23:50:01"}
        live = {"models": {"m": {"m5": 0.5, "m60": None}}, "updated": "2026-12-23 23:55:02"}
        write(gateway.COST_CACHE, json.dumps(cost).encode())
        write(gateway.LIVE_CACHE, json.dumps(live).encode())
        with mock.patch.object(server, "_refresh_stats") as refresh:
            data = json.loads(self.get("/data.json")[2])
        self.assertEqual(data["stats"], {"cost": {**cost, "state": "ok"}, "live": {**live, "state": "ok"},
                                         "reason": ""})
        self.assertFalse(data["stats_pending"])  # 缓存是刚写的，不用再查
        refresh.assert_not_called()
        gateway.COST_CACHE.write_bytes("坏掉的缓存".encode())  # 缓存坏了就当没有，也不报错
        gateway.LIVE_CACHE.write_bytes("坏掉的缓存".encode())
        with mock.patch.object(server, "_refresh_stats"):
            self.assertIsNone(json.loads(self.get("/data.json")[2])["stats"])

    def test_data_json_refreshes_stale_stats_in_background(self):
        live = {"models": {"m": {"m5": 0.5, "m60": None}}, "updated": "2026-12-23 23:55:02"}
        write(gateway.LIVE_CACHE, json.dumps(live).encode(), mtime=time.time() - 31)  # 过了 30 秒的有效期
        write(gateway.COST_CACHE, json.dumps({"days": {"1": {}}, "updated": "2026-12-23 23:50:01"}).encode())
        calls = []
        fresh = {"models": {"m": {"m5": 0.9, "m60": 0.8}}, "updated": "2026-12-24 00:30:00"}

        def stats():  # 和真的 gateway.stats() 一样：查到了就把缓存文件盖掉
            calls.append(1)
            write(gateway.LIVE_CACHE, json.dumps(fresh).encode())
            return {"state": "ok", "cost": None, "live": {**fresh, "state": "ok"}, "reason": ""}

        with mock.patch.object(gateway, "stats", side_effect=stats):
            data = json.loads(self.get("/data.json")[2])
            self.assertEqual((data["stats"]["live"]["state"], data["stats"]["cost"]["state"]),
                             ("stale", "ok"))  # 旧的立刻给，同时标着“更新中”
            self.assertTrue(data["stats_pending"])
            for _ in range(500):  # 等后台线程查完
                if calls and not server._stats["refreshing"]:
                    break
                time.sleep(0.01)
            data = json.loads(self.get("/data.json")[2])
            self.assertEqual(data["stats"]["live"], {**fresh, "state": "ok"})  # 页面过一会儿再来取就是新的
            self.assertFalse(data["stats_pending"])
            self.get("/data.json")
            self.assertEqual(calls, [1])  # 都新鲜了，不再查

    def test_data_json_does_not_hammer_the_gateway_when_stats_stay_stale(self):
        # 一直拿不到新的（断网）：缓存始终是旧的，页面又每 1.2 秒来取一次，后台最多 30 秒查一次
        write(gateway.LIVE_CACHE, json.dumps({"models": {}, "updated": "2026-12-23 23:55:02"}).encode(),
              mtime=time.time() - 31)
        write(gateway.COST_CACHE, json.dumps({"days": {"1": {}}, "updated": "2026-12-23 23:50:01"}).encode())
        with mock.patch.object(server, "_refresh_stats",
                               side_effect=lambda: server._stats.update(refreshing=False)) as refresh:
            first = json.loads(self.get("/data.json")[2])
            for _ in range(500):
                if not server._stats["refreshing"]:
                    break
                time.sleep(0.01)
            for _ in range(5):
                again = json.loads(self.get("/data.json")[2])
            self.assertEqual(refresh.call_count, 1)
        self.assertTrue(first["stats_pending"])  # 正在查：页面会再来取
        self.assertFalse(again["stats_pending"])  # 查过了还是旧的：不再让页面空转
        self.assertEqual(again["stats"]["live"]["state"], "stale")

    def test_data_json_hides_stats_when_login_expired(self):
        # 登录态是同一份：额度失效了，可用性和金额也一样不给旧数
        write(gateway.COST_CACHE, json.dumps({"days": {"1": {}}, "updated": "2026-12-23 23:50:01"}).encode())
        write(gateway.LIVE_CACHE, json.dumps({"models": {}, "updated": "2026-12-23 23:55:02"}).encode())
        with mock.patch.object(server, "_refresh_stats"):
            server._stats.update(state="expired", reason="续期被拒（HTTP 401）")
            self.assertIsNone(json.loads(self.get("/data.json")[2])["stats"])
            server._stats.update(state=None, reason="")
            server._quota.update(state="expired", reason="续期被拒（HTTP 401）")
            self.assertIsNone(json.loads(self.get("/data.json")[2])["stats"])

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
