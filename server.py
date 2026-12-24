#!/usr/bin/env python3
"""本机 AI 编码用量（ZCode、Codex、Claude Code）：签名卡的数据和图表页的服务

数据源:
  - ~/.zcode/cli/db/db.sqlite 的 model_usage 表（调用次数 / token 总量）
  - ~/.codex 下的 Codex 会话记录（近 7 天合计里的 Codex 用量）
  - ~/.claude/projects 下的 Claude Code 命令行会话记录，和 Claude 桌面版的
    用量清单（近 7 天合计里的 Claude Code 用量）
  - 本机 git 仓库的提交统计（代码增删行数），找哪些仓库见 find_repos()
  - GLM 网关控制台的额度（账面余额、已用额度、今日已用）：由 gateway.py 去查，这里不自己发请求，
    只把它的缓存给图表页，见 quota_now()。按模型的金额和盯着的那几个模型的可用性也一样，见 stats_now()

两个进程共用这一个文件：
  - feishu_link_preview.py 是飞书签名卡的回调，直接 import 这里的 get_data()，
    数字不经过网页
  - 本文件作为服务运行时，只给菜单栏图标点开的图表页提供东西：/chart 是页面，
    /data.json 是它的数据，/static/ 是画图用的脚本，/skins 是皮肤（有哪些、选了哪套、背景多浓、背景图），
    页面用 POST /skin 改后两样。只监听 127.0.0.1。
  以前这里还有一个对局域网开放的网页面板（/），2026-11-28 去掉了，/ 现在转到图表页。
"""
import calendar
import json
import sqlite3
import subprocess
import threading
import time
from email.utils import formatdate, parsedate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import gateway  # 控制台的额度，图表页合计行的右端要显示；它只读同目录的 .env，不依赖这里的任何东西
import skins  # 皮肤有哪些、选了哪套、背景多浓，记在 skins/ 目录和 .cache/skin.json 里，见 skins.py

HERE = Path(__file__).resolve().parent
DB = Path.home() / ".zcode/cli/db/db.sqlite"
CODEX = Path.home() / ".codex"
CLAUDE = Path.home() / ".claude" / "projects"
# Claude 桌面版本地代理模式的用量清单，新旧两个版本的目录名不同
CLAUDE_LEDGERS = [
    Path.home() / "Library/Application Support/Claude/local-agent-mode-sessions",
    Path.home() / "Library/Application Support/Claude-3p/local-agent-mode-sessions",
]
PROJECTS = Path.home() / "Projects"
# ~/Projects 之外，AI 工具放工作树和草稿的地方，提交可能落在别的仓库里
WORK_ROOTS = [
    Path.home() / ".codex" / "worktrees",   # Codex 的工作树
    Path.home() / ".zcode" / "worktrees",   # ZCode 的工作树
    Path.home() / ".zcode" / "workspace",   # ZCode 的草稿工作区
]
PORT = 8787
TZ = 28800  # UTC+8
CACHE_TTL = 60  # 数据缓存秒数
USAGE_DAYS = 30  # 图表数据覆盖的天数
QUOTA_TTL = 120  # 秒。控制台额度的缓存过了这么久，先把旧的给出去，后台再查
QUOTA_RETRY = 60  # 秒。后台查额度最多这么久一次，断网时别跟着页面的请求一次次去试
STATS_RETRY = 30  # 秒。后台查按模型的金额和可用性最多这么久一次，同上
GIT_CACHE = HERE / ".cache" / "git-stats.json"  # 代码增删行数的缓存，见 git_daily()
GIT_CACHE_TTL = 1800  # 秒。提交不会那么频繁，半小时算一次就够
CHART = HERE / "chart.html"
STATIC = HERE / "static"

_cache = {"ts": 0.0, "data": None}
_usage_cache = {"ts": 0.0, "data": None, "refreshing": False}
_usage_lock = threading.Lock()  # 只用来保证后台重算同一时刻只跑一个
_quota = {"tried": 0.0, "refreshing": False, "state": None, "reason": ""}  # 见 quota_now()
_stats = {"tried": 0.0, "refreshing": False, "state": None, "reason": ""}  # 见 stats_now()


def q_all(sql: str, params=()):
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as con:
        return con.execute(sql, params).fetchall()


def find_repos(groups=None) -> list:
    """要统计的仓库主目录，已去重

    每组里找一个 .git，最多看 4 层。.git 是目录，这里就是仓库本身；是文件，
    说明这里是别处某个仓库的工作树，提交记录存在主仓库里，所以顺着它找到主仓库
    再统计。主仓库在 ~/Projects 之外时，不这样做就会漏掉工作树里的提交。
    同一仓库的多个工作树只算一次。
    """
    repos = set()
    for roots in groups or [[PROJECTS], [p for p in WORK_ROOTS if p.is_dir()]]:
        try:
            dots = subprocess.run(
                ["find", *map(str, roots), "-maxdepth", "4", "-name", ".git"],
                capture_output=True, text=True, timeout=20,
            ).stdout.splitlines()
        except Exception:
            continue
        for dot in dots:
            repo = Path(dot).parent
            if Path(dot).is_file():
                try:
                    common = subprocess.run(
                        ["git", "-C", str(repo), "rev-parse",
                         "--path-format=absolute", "--git-common-dir"],
                        capture_output=True, text=True, timeout=20,
                    ).stdout.strip()
                except Exception:
                    continue
                if not common:  # 指向的主仓库已经不在了
                    continue
                repo = Path(common).parent
            repos.add(str(repo.resolve()))  # 统一成真实路径，否则软链接会让同一仓库出现两种写法
    return sorted(repos)


def git_daily(days: int, now=None) -> dict:
    """近 N 天各日代码增删行数 {日期: [提交数, 新增, 删除]}，结果缓存半小时

    现算一遍要把找到的仓库挨个跑一次 git log（2026-11-28 实测 12 个仓库约 0.8 秒），
    而代码行数只在提交之后才会变，所以算完存进 GIT_CACHE，半小时内再要就直接用。
    签名卡和菜单栏图标是两个进程，都走这里，缓存对两边都管用。缓存读不出来或坏了，
    就当没有，现算一遍。
    """
    now = time.time() if now is None else now
    cached = _read_git_cache(now)
    if cached is not None and cached[0] == days:
        return dict(cached[1])
    stats = git_daily_now(days)
    try:
        GIT_CACHE.parent.mkdir(parents=True, exist_ok=True)
        pending = GIT_CACHE.with_name(GIT_CACHE.name + ".tmp")
        pending.write_text(json.dumps({"ts": now, "days": days, "stats": stats}))
        pending.replace(GIT_CACHE)  # 先写临时文件再改名，别的进程不会读到写了一半的
    except OSError:
        pass
    return dict(stats)


def _read_git_cache(now: float):
    """缓存里有半小时内的结果就返回 (天数, {日期: [...]})，否则返回 None"""
    try:
        data = json.loads(GIT_CACHE.read_text())
        if not isinstance(data, dict) or now - data.get("ts", 0) > GIT_CACHE_TTL:
            return None
        return data["days"], {day: list(row) for day, row in data["stats"].items()}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def git_daily_now(days: int) -> dict:
    """近 N 天各日代码增删行数 {日期: [提交数, 新增, 删除]}，每次都现算"""
    stats: dict[str, list] = {}
    for repo in find_repos():
        try:
            out = subprocess.run(
                ["git", "-C", repo, "log", "--all",
                 "--since", f"{days} days ago", "--numstat",
                 "--pretty=COMMIT|%ad", "--date=format-local:%Y-%m-%d"],
                capture_output=True, text=True, timeout=20,
            ).stdout
        except Exception:
            continue
        day = None
        for line in out.splitlines():
            if line.startswith("COMMIT|"):
                day = line.split("|")[1]
                stats.setdefault(day, [0, 0, 0])
                stats[day][0] += 1
            elif "\t" in line and day:
                parts = line.split("\t")
                if parts[0].isdigit():
                    stats[day][1] += int(parts[0])
                    stats[day][2] += int(parts[1])
    return stats


def window_start(days: int, now=None) -> tuple:
    """近 N 天的窗口，按 UTC+8 的自然日：返回 (窗口第一天的天序号, 窗口开始的时间戳)

    时间戳留了 2 分钟余量，调用方用它跳过窗口开始之前就没再写过的文件。
    签名卡（collect()）和图表页（collect_usage()）都用它定窗口。
    """
    now = time.time() if now is None else now
    first_day = int((now + TZ) // 86400) - days + 1
    return first_day, first_day * 86400 - TZ - 120


def day_number(ts: float) -> int:
    """UTC 时间戳（秒）归到 UTC+8 的天序号"""
    return int((ts + TZ) // 86400)


def local_day(iso_utc: str) -> int:
    """会话文件里的 UTC 时间戳（2026-11-26T08:35:01.426Z）归到 UTC+8 的天序号"""
    return day_number(calendar.timegm(time.strptime(iso_utc[:19], "%Y-%m-%dT%H:%M:%S")))


def summarize(items, first_day, split=False) -> dict:
    """按天汇总用量 {日期: [...]}

    用量是一条条的 (天序号, 模型, 调用数, 非缓存输入, 缓存读, 缓存写, 输出)，
    模型这里不用。窗口外的天不算。每项默认是 [调用数, token 合计]，与 model_usage
    的 computed_total_tokens 同口径（输入含缓存读写 + 输出）；split 为真时是
    [调用数, 非缓存输入, 缓存读, 缓存写, 输出]。
    """
    stats: dict[str, list] = {}
    for day_no, _model, calls, *usage in items:
        if day_no < first_day:
            continue
        day = time.strftime("%Y-%m-%d", time.gmtime(day_no * 86400))
        row = stats.setdefault(day, [0] * (5 if split else 2))
        row[0] += calls
        if split:
            for i, tokens in enumerate(usage, 1):
                row[i] += tokens
        else:
            row[1] += sum(usage)
    return stats


def zcode_items(days: int, now=None) -> list:
    """ZCode 的用量 [(天序号, 模型, 调用数, 非缓存输入, 缓存读, 缓存写, 输出)]

    取自用量库的 model_usage 表，按天和模型分组，一条对应表里的若干行。这张表的
    input_tokens 已经把缓存读写算在里面，computed_total_tokens = input_tokens +
    output_tokens（2026-11-27 核对全表 15091 行都成立），所以非缓存输入要把
    两项缓存减掉。模型名取 model_id 的最后一段：库里有几条老记录把它存成了
    "提供方/模型" 的样子。
    """
    first_day, _ = window_start(days, now)
    since = time.strftime("%Y-%m-%d", time.gmtime(first_day * 86400))
    rows = q_all(
        f"SELECT date(started_at/1000 + {TZ}, 'unixepoch') AS d, model_id, COUNT(*), "
        "SUM(input_tokens - cache_read_input_tokens - cache_creation_input_tokens), "
        "SUM(cache_read_input_tokens), SUM(cache_creation_input_tokens), SUM(output_tokens) "
        "FROM model_usage WHERE d >= ? GROUP BY d, model_id ORDER BY d", (since,))
    return [(calendar.timegm(time.strptime(day, "%Y-%m-%d")) // 86400,
             (model or "").split("/")[-1].strip(), reqs, *[v or 0 for v in totals])
            for day, model, reqs, *totals in rows]


def zcode_daily(days: int, now=None, split=False) -> dict:
    """ZCode 近 N 天各日用量 {日期: [...]}，每项的含义见 summarize()"""
    first_day, _ = window_start(days, now)
    return summarize(zcode_items(days, now), first_day, split)


def codex_items(root: Path, first_day: int, mtime_from: float) -> list:
    """Codex 的用量 [(天序号, 模型, 调用数, 非缓存输入, 缓存读, 缓存写, 输出)]

    每次模型请求在会话文件里记一行 token_usage_record，这一行不带模型名，模型
    记在每一轮开头的 turn_context 行里，所以顺着文件往下读，最近一条 turn_context
    的模型就是后面用量记录的模型。usage.input_tokens 已经把缓存读写算在里面，
    total_tokens = input_tokens + output_tokens（2026-11-27 核对全部 1714 条都
    成立），所以非缓存输入要把两项缓存减掉，与 model_usage 的 computed_total_tokens
    同口径。同文件里的 token_count 事件会把同一次请求重复上报，不能用。
    """
    items = []
    seen: set = set()  # response_id，同一次请求记了两行也只算一次
    for sub in ("sessions", "archived_sessions"):
        for path in (root / sub).rglob("*.jsonl"):
            model = ""
            try:
                if path.stat().st_mtime < mtime_from:
                    continue
                with path.open("rb") as fh:
                    for line in fh:
                        if (b'"token_usage_record"' not in line
                                and b'"turn_context"' not in line):
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:  # 末行可能正在写入
                            continue
                        if rec.get("type") == "turn_context":
                            model = (rec.get("payload") or {}).get("model") or model
                            continue
                        if rec.get("type") != "token_usage_record":
                            continue
                        payload = rec["payload"]
                        rid = payload.get("response_id")
                        day_no = local_day(rec["timestamp"])
                        if day_no < first_day or (rid and rid in seen):
                            continue
                        if rid:
                            seen.add(rid)
                        usage = payload["usage"]
                        read = usage.get("cached_input_tokens") or 0
                        write = usage.get("cache_write_input_tokens") or 0
                        items.append((day_no, model, 1,
                                      (usage.get("input_tokens") or 0) - read - write,
                                      read, write, usage.get("output_tokens") or 0))
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return items


def codex_daily(days: int, root: Path = None, now=None, split=False) -> dict:
    """Codex 近 N 天各日用量 {日期: [...]}，每项的含义见 summarize()"""
    root = CODEX if root is None else root  # 调用时才取，测试里换掉目录才管用
    first_day, mtime_from = window_start(days, now)
    return summarize(codex_items(root, first_day, mtime_from), first_day, split)


def claude_cli_items(root: Path, first_day: int, mtime_from: float) -> list:
    """Claude Code 命令行版的用量 [(天序号, 模型, 调用数, 非缓存输入, 缓存读, 缓存写, 输出)]

    模型取 message.model。每次请求在会话文件里写一到多行 type=assistant 的记录
    （输出了几个内容块就写几行），所以按 message.id 全局去重，各行用量不一致时取
    总量最大的那行；不去重会虚高三倍多。
    usage 是 Anthropic 的口径，input_tokens 不含缓存，四项直接相加就是总量，与
    model_usage 的 computed_total_tokens 同口径。用量为 0 的是出错请求，不算。
    子代理（isSidechain）的请求也是真实用量，一并计入。
    """
    best: dict = {}  # message.id -> 一条用量，同一次请求写了多行时取总量最大的那行
    items = []
    for path in root.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime < mtime_from:
                continue
            with path.open("rb") as fh:
                for line in fh:
                    if (b'"type":"assistant"' not in line
                            and b'"type": "assistant"' not in line):
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:  # 末行可能正在写入
                        continue
                    message = rec.get("message") or {}
                    raw = message.get("usage")
                    if rec.get("type") != "assistant" or not raw:
                        continue
                    usage = (raw.get("input_tokens") or 0,
                             raw.get("cache_read_input_tokens") or 0,
                             raw.get("cache_creation_input_tokens") or 0,
                             raw.get("output_tokens") or 0)
                    if not sum(usage):
                        continue
                    day_no = local_day(rec["timestamp"])
                    if day_no < first_day:
                        continue
                    rid = message.get("id")
                    item = (day_no, message.get("model") or "", 1, *usage)
                    if rid and sum(best.get(rid, (0, "", 0, 0, 0, 0, 0))[3:]) >= sum(usage):
                        continue  # 同一次请求的另一行
                    if rid:
                        best[rid] = item
                    else:
                        items.append(item)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return items + list(best.values())


def claude_desktop_items(ledgers, first_day: int, mtime_from: float) -> list:
    """Claude 桌面版本地代理模式里 Code 会话的用量 [(天序号, 模型, 调用数, 非缓存输入, 缓存读, 缓存写, 输出)]

    桌面版不往 ~/.claude/projects 写，而是每天写一份用量清单
    （usage-ledger/<日期>.ndjson），一行一步操作，这一步用到的调用按模型列在
    models 里，模型名就是键，这里把每个模型条目算作一次调用。清单里还混着
    Cowork 会话（surface=cowork），那不算 Claude Code。缓存写的 5 分钟、1 小时
    明细是 cacheWriteTokens 的细分，不能再加一遍。
    """
    items = []
    for ledger in ledgers:
        if not ledger.is_dir():
            continue
        for path in ledger.rglob("*.ndjson"):
            try:
                if path.stat().st_mtime < mtime_from:
                    continue
                with path.open("rb") as fh:
                    for line in fh:
                        try:
                            rec = json.loads(line)
                        except ValueError:  # 末行可能正在写入
                            continue
                        if rec.get("surface") != "code":
                            continue
                        day_no = day_number(rec["ts"] / 1000)
                        if day_no < first_day:
                            continue
                        for model, raw in (rec.get("models") or {}).items():
                            usage = (raw.get("inputTokens") or 0,
                                     raw.get("cacheReadTokens") or 0,
                                     raw.get("cacheWriteTokens") or 0,
                                     raw.get("outputTokens") or 0)
                            if sum(usage):
                                items.append((day_no, model, 1, *usage))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return items


def claude_daily(days: int, root: Path = None, ledgers=None, now=None, split=False) -> dict:
    """Claude Code 近 N 天各日用量 {日期: [...]}，每项的含义见 summarize()

    命令行版和桌面版的 Code 模式各记各的，两处记录的是不同的调用，直接相加。
    口径都是输入（含缓存写、缓存读）+ 输出，与 model_usage 的
    computed_total_tokens 同口径。时间戳是 UTC，这里按 UTC+8 归天，
    窗口和 collect() 一样。具体怎么读见上面两个函数。
    """
    root = CLAUDE if root is None else root  # 调用时才取，测试里换掉目录才管用
    first_day, mtime_from = window_start(days, now)
    items = claude_cli_items(root, first_day, mtime_from)
    items += claude_desktop_items(ledgers or CLAUDE_LEDGERS, first_day, mtime_from)
    return summarize(items, first_day, split)


def week_code() -> tuple:
    """近 7 天（今天和前 6 个自然日，北京时间）的代码行数 (提交数, 新增, 删除)

    git_daily() 取的是近 7×24 小时的滚动窗口，比 7 个自然日略长，这里只数落在这 7 天里的。
    签名卡和菜单栏图标都从这里拿，两边是同一个窗口、同一份缓存。
    """
    first_day, _ = window_start(7)
    since = time.strftime("%Y-%m-%d", time.gmtime(first_day * 86400))
    commits = add = dele = 0
    for day, (c, a, d) in git_daily(7).items():
        if day >= since:
            commits, add, dele = commits + c, add + a, dele + d
    return commits, add, dele


def collect():
    """签名卡要的数：近 7 天合计 {"week": {reqs, total_m, commits, add, del}, "updated"}

    三个工具的调用次数和 tokens 按天采上来（和图表页是同一套函数，今天和前 6 个自然日），
    7 天相加；再加上同一批日子的代码增删行。以前这里只按天列 ZCode，另外两个工具直接
    并进合计，是只有 ZCode 那会儿留下的写法，2026-11-28 统一了。
    """
    first_day, _ = window_start(7)
    reqs = tokens = 0
    for items in usage_by_tool(7).values():
        for row in summarize(items, first_day, split=True).values():
            reqs += row[0]
            tokens += sum(row[1:])
    commits, add, dele = week_code()
    return {
        "week": {"reqs": reqs, "total_m": round(tokens / 1e6, 1),
                 "commits": commits, "add": add, "del": dele},
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def get_data():
    if time.time() - _cache["ts"] > CACHE_TTL or _cache["data"] is None:
        _cache["data"] = collect()
        _cache["ts"] = time.time()
    return _cache["data"]


def group_by_model(by_tool: dict, first_day: int) -> dict:
    """各工具的用量合成 {模型: {工具: {日期: [...]}}}，每项的含义见 summarize()

    模型名不分大小写归到一起，写法取先出现的那个；没有模型名的记在“(未知)”下。
    """
    stats: dict = {}  # 小写模型名 -> {工具: {日期: [...]}}
    names: dict = {}
    for tool, items in by_tool.items():
        for day_no, model, calls, *usage in items:
            if day_no < first_day:
                continue
            shown = model.strip() or "(未知)"
            names.setdefault(shown.lower(), shown)
            day = time.strftime("%Y-%m-%d", time.gmtime(day_no * 86400))
            row = stats.setdefault(shown.lower(), {}).setdefault(tool, {}).setdefault(day, [0] * 5)
            row[0] += calls
            for i, tokens in enumerate(usage, 1):
                row[i] += tokens
    return {names[key]: table for key, table in stats.items()}


def usage_by_tool(days, now=None) -> dict:
    """三个工具近 N 天的用量 {工具: [一条条用量]}，工具按固定顺序"""
    first_day, mtime_from = window_start(days, now)
    return {
        "ZCode": zcode_items(days, now),
        "Codex": codex_items(CODEX, first_day, mtime_from),
        "Claude Code": (claude_cli_items(CLAUDE, first_day, mtime_from)
                        + claude_desktop_items(CLAUDE_LEDGERS, first_day, mtime_from)),
    }


def collect_usage(days, now=None) -> dict:
    """近 N 天各工具各日的用量，不缓存

    {"days": [日期, …], "tools": [工具, …],
     "usage": {工具: {日期: [调用数, 非缓存输入, 缓存读, 缓存写, 输出]}},
     "models": {模型: {工具: {日期: [调用数, 非缓存输入, 缓存读, 缓存写, 输出]}}}}
    日期升序、工具按固定顺序；没有用量的日子和组合不出现在里面，调用方按 0 算。
    token 是完整口径（输入含缓存读写 + 输出），三个工具相加与签名卡一致，
    按模型的数字把各工具加起来也是同一个合计。
    """
    first_day, _ = window_start(days, now)
    by_tool = usage_by_tool(days, now)
    return {
        "days": [time.strftime("%Y-%m-%d", time.gmtime(n * 86400))
                 for n in range(first_day, first_day + days)],
        "tools": list(by_tool),
        "usage": {tool: summarize(items, first_day, split=True)
                  for tool, items in by_tool.items()},
        "models": group_by_model(by_tool, first_day),
    }


def _refresh_usage():
    """在后台重算一遍用量，写进缓存。失败就留着旧数据，下次有请求来再试。"""
    with _usage_lock:
        if _usage_cache["refreshing"]:
            return
        _usage_cache["refreshing"] = True
    try:
        data = collect_usage(USAGE_DAYS)
        _usage_cache.update(data=data, ts=time.time())
    except Exception as e:  # noqa: BLE001
        print(f"[usage] 后台重算失败: {type(e).__name__}: {e}", flush=True)
    finally:
        _usage_cache["refreshing"] = False


def usage_daily(now=None) -> dict:
    """近 USAGE_DAYS 天各工具各日的用量，外加两个字段：
    stale（是不是上一次算出来的旧数）和 computed（算出来的时刻，Unix 时间戳）

    给了 now 就现算、不走缓存，方便测试。不给 now 就读缓存，而读缓存永远不等人：
    图表页每次打开都要从头加载，重算一遍要大半秒，等的话就是大半秒白屏，所以缓存
    过了 CACHE_TTL 秒，先把上一次的结果给出去（stale 为真），同时在后台重算，
    调用方过一两秒再来要就是新的。只有服务刚启动、手里还没有任何缓存时才现算。
    """
    if now is not None:
        return collect_usage(USAGE_DAYS, now)
    if _usage_cache["data"] is None:
        _usage_cache.update(data=collect_usage(USAGE_DAYS), ts=time.time())  # 只在启动后发生一次，出错就把异常抛给调用方
    elif time.time() - _usage_cache["ts"] > CACHE_TTL:
        threading.Thread(target=_refresh_usage, daemon=True).start()
    return {**_usage_cache["data"], "computed": _usage_cache["ts"],
            "stale": time.time() - _usage_cache["ts"] > CACHE_TTL}


def _refresh_quota():
    """在后台查一次控制台的额度，查到了 gateway 会写它的缓存文件。结果的状态记在 _quota 里，
    失败就留着旧数。refreshing 由 quota_now() 在启动这个线程之前就置上，这里只负责清掉。"""
    try:
        result = gateway.current()
        _quota.update(state=result["state"], reason=result.get("reason", ""))
    except Exception as e:  # noqa: BLE001
        print(f"[quota] 后台查询失败: {type(e).__name__}: {e}", flush=True)
    finally:
        _quota["refreshing"] = False


def quota_now():
    """控制台的额度，给图表页用：(额度或 None, 是不是正在后台查)

    额度是 {"remain", "used", "today_used", "updated", "state"}，没配置时是 None（today_used 是今天
    用掉的，这次没拿到时是 None，页面那一行就不显示）。读的是 gateway 的缓存文件
    （gateway.CACHE）。菜单栏图标每 5 分钟查一次额度也会写它，所以这里拿到的通常就是图标上
    那个数，两边不用各查各的。缓存过了 QUOTA_TTL 秒就像用量一样不等人：先把旧的给出去，
    同时在后台再查一次，页面过一会儿再来要就是新的。没配过（.env 里没地址，或者没有登录态）
    时 current() 不会发请求，这里也就跟着是 None。登录态失效时只有 state 和 reason，页面看到
    这个状态就不显示旧数。

    第二个返回值在启动后台查询的那一刻就定了：后台查询可能几十毫秒就完事，等组装响应时
    再去读标志位，读到的可能已经是“查完了”，页面就不会再来取新的。
    """
    now = time.time()
    data = gateway.read_cache()  # 先把旧数拿到手，再去启动后台查询，不然两者抢着读写同一个文件
    try:
        age = now - gateway.CACHE.stat().st_mtime
    except OSError:
        age = float("inf")  # 还没有缓存文件
    updating = _quota["refreshing"]  # 上一个请求启动的查询还没完
    if age > QUOTA_TTL and now - _quota["tried"] > QUOTA_RETRY and not _quota["refreshing"]:
        _quota.update(tried=now, refreshing=True)
        updating = True
        try:
            threading.Thread(target=_refresh_quota, daemon=True).start()
        except RuntimeError:  # 起不了线程（极少见），别让 refreshing 一直挂着
            _quota["refreshing"] = False
    if _quota["state"] == "expired":
        return {"state": "expired", "reason": _quota["reason"]}, updating
    return ({**data, "state": "ok"} if data else None), updating


def _refresh_stats():
    """在后台查一次按模型的金额和可用性，查到了 gateway 会写它的两个缓存文件。结果的状态记在 _stats 里"""
    try:
        result = gateway.stats()
        _stats.update(state=result["state"], reason=result.get("reason", ""))
    except Exception as e:  # noqa: BLE001
        print(f"[stats] 后台查询失败: {type(e).__name__}: {e}", flush=True)
    finally:
        _stats["refreshing"] = False


def stats_now():
    """按模型的金额和盯着的那几个模型的可用性，给图表页用：(数据或 None, 是不是正在后台查)

    数据是 {"cost": {"days", "updated", "state"}, "live": {"models", "updated", "state"}, "reason"}，读的是
    gateway 的两个缓存文件（COST_CACHE、LIVE_CACHE），菜单栏图标每 5 分钟查的时候也会写它们。可用性是
    实时的、金额每 10 分钟一批，哪部分过了自己的有效期（gateway.outdated()）就像额度一样不等人：先把旧的
    给出去，同时在后台再查，那一部分的 state 是 stale。没配、登录态失效时是 None，页面上那一条和金额都
    不显示。
    """
    data = gateway.cached_stats()
    updating = _stats["refreshing"]  # 上一个请求启动的查询还没完
    stale = gateway.outdated()
    if stale and time.time() - _stats["tried"] > STATS_RETRY and not updating:
        _stats.update(tried=time.time(), refreshing=True)
        updating = True
        try:
            threading.Thread(target=_refresh_stats, daemon=True).start()
        except RuntimeError:  # 起不了线程（极少见），别让 refreshing 一直挂着
            _stats["refreshing"] = False
    if _stats["state"] in ("expired", "unconfigured") or _quota["state"] == "expired":
        return None, updating
    if not (data["cost"] or data["live"]):
        return None, updating
    data["reason"] = _stats["reason"] if stale else ""
    return data, updating


def chart_version() -> str:
    """chart.html 的版本号。页面发现它变了就重新加载自己，浮层里跟着换成新页面"""
    try:
        st = CHART.stat()
    except OSError:
        return ""
    return f"{int(st.st_mtime)}-{st.st_size}"


def fmt_tokens(total_m):
    """token 总量（单位 M）：不足 1000M 显示 M，达到 1000M 换算成 B"""
    return f"{total_m:.1f}M" if total_m < 1000 else f"{total_m / 1000:.2f}B"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            # 网页面板 2026-11-28 去掉了，旧链接和书签转到图表页
            self.send_response(302)
            self.send_header("Location", "/chart")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif (path in ("/data.json", "/chart", "/skins") or path.startswith("/static/")
              or path.startswith("/skins/")):
            self.serve_chart(path)
        else:
            self.send_error(404, "not found")

    def do_POST(self):
        if urlsplit(self.path).path == "/skin":
            self.choose_skin()
        else:
            self.send_error(404, "not found")

    def choose_skin(self):
        """页面在下拉里选了哪套皮肤、背景拖到多浓（右上角那个下拉）。别的网站也能往 127.0.0.1 发 POST，
        所以除了看来源地址，还看 Origin 是不是这个服务自己"""
        origin = f"http://127.0.0.1:{self.server.server_address[1]}"
        if self.client_address[0] != "127.0.0.1" or self.headers.get("Origin") != origin:
            self.send_error(403, "skins can only be changed from the chart on this Mac")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 < length <= 256:  # 就是 {"id": "…", "density": 43} 这么短
            self.send_error(400, "bad request")
            return
        try:
            # 两样可以只给一样：只拖了滑杆就只有 density。带了别的键就整个不收：字段名写错了要能发现，
            # 不然收下一半，页面换了、服务端没记全
            ask = json.loads(self.rfile.read(length))
            if not isinstance(ask, dict) or set(ask) - {"id", "density"}:
                raise ValueError("不是对象，或者带了不认识的项")
            record = skins.choose(skin_id=ask.get("id"), density=ask.get("density"))
        except (ValueError, KeyError, TypeError, UnicodeDecodeError):  # 不是 json、什么都没给、没有这套皮肤、浓淡不对
            self.send_error(400, "unknown skin")
            return
        self.send_bytes(json.dumps({"current": record["id"], "density": record["density"]}).encode("utf-8"),
                        "application/json; charset=utf-8")

    def send_bytes(self, body: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, target: Path, content_type: str, cache: str):
        """发一个文件，带上 Last-Modified 和 Cache-Control。

        浏览器下次会带着 If-Modified-Since 来问“变了吗”，没变就回 304、不重发内容。
        浮层每次打开都要重新加载页面，这样至少画图库不用一遍遍重新下载。
        """
        try:
            st = target.stat()
        except OSError:
            self.send_error(404, "not found")
            return
        since = self.headers.get("If-Modified-Since")
        try:
            since_ts = calendar.timegm(parsedate(since)) if since else None
        except (TypeError, ValueError):  # 头是坏的就当没问，照常发
            since_ts = None
        if since_ts is not None and since_ts >= int(st.st_mtime):
            self.send_response(304)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        try:
            body = target.read_bytes()
        except OSError:
            self.send_error(404, "not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Last-Modified", formatdate(st.st_mtime, usegmt=True))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def serve_chart(self, path):
        # 服务本来就只监听 127.0.0.1，这里再拦一道：按天按模型的明细只给本机看
        if self.client_address[0] != "127.0.0.1":
            self.send_error(403, "the chart is only available on this Mac")
            return
        if path == "/data.json":
            try:
                data = usage_daily()
                quota, updating = quota_now()
                stats, stats_updating = stats_now()
            except Exception as e:  # noqa: BLE001
                self.send_error(503, f"data unavailable: {e}")
                return
            # updated 是数据算出来的时刻，不是回这个响应的时刻：stale 为真时两者差着一会儿
            payload = {**data, "quota": quota, "stats": stats,
                       "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(data["computed"])),
                       "chart_version": chart_version()}
            del payload["computed"]
            # 额度正在后台查也算“更新中”，页面看到 stale 会过 1.2 秒再来取一次。
            # 手里连旧数都没有时（没配置）不算，免得页面白等一轮
            payload["stale"] = data["stale"] or (updating and quota is not None)
            # 可用性和金额在后台查时也让页面过一会儿再来取，但那是另两个接口的事，右上角不写“更新中”
            payload["stats_pending"] = stats_updating and stats is not None
            self.send_bytes(json.dumps(payload).encode("utf-8"),
                            "application/json; charset=utf-8")
        elif path == "/skins":
            # 有哪些皮肤、现在选的是哪套、背景多浓。每次都现读：加一个目录、换一张背景图，页面下一次取数就能看到
            listing = skins.load()
            for skin in listing:
                skin["bg"] = {tone: f"/skins/{skin['id']}/{name}" for tone, name in skin["bg"].items()}
            record = skins.saved()
            self.send_bytes(json.dumps({"current": skins.current(listing)["id"], "density": record["density"],
                                        "skins": listing}, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8")
        elif path.startswith("/skins/"):
            # 背景图：/skins/<id>/<文件名>。只发那套皮肤的 skin.json 里点了名的图，目录里别的东西不给
            skin_id, _, name = path[len("/skins/"):].partition("/")
            listing = skins.load()
            if not any(skin["id"] == skin_id and name in skin["bg"].values() for skin in listing):
                self.send_error(404, "not found")
                return
            target = skins.folder(skin_id) / name
            types = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
            # 图可能被换掉，不让浏览器久存；带着 Last-Modified，没换过它会自己用缓存里的
            self.send_file(target, types.get(target.suffix.lower(), "application/octet-stream"), "no-cache")
        elif path == "/chart":
            self.send_file(CHART, "text/html; charset=utf-8", "no-cache")
        else:
            target = STATIC / path[len("/static/"):]
            if target.parent != STATIC:  # 不许借路径读到 static 之外
                self.send_error(404, "not found")
                return
            types = {".js": "text/javascript; charset=utf-8",
                     ".css": "text/css; charset=utf-8"}
            # 库文件一天之内直接用浏览器里的缓存；换版本时记得同步改 chart.html 里地址后的 ?v=
            self.send_file(target, types.get(target.suffix, "application/octet-stream"), "max-age=86400")

    def log_message(self, *args):  # 静默访问日志
        pass


if __name__ == "__main__":
    # 只监听本机：图表页是给菜单栏图标用的，别的机器连不上
    print(f"serving on 127.0.0.1:{PORT}")
    threading.Thread(target=_refresh_usage, daemon=True).start()  # 先把数据算好，第一次打开图表页就不用等
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
