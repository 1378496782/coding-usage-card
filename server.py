#!/usr/bin/env python3
"""GLM Coding 用量实时卡片服务

数据源:
  - ~/.zcode/cli/db/db.sqlite 的 model_usage 表（调用次数 / token 总量）
  - ~/.codex 下的 Codex 会话记录（近 7 天合计里的 Codex 用量）
  - ~/.claude/projects 下的 Claude Code 命令行会话记录，和 Claude 桌面版的
    用量清单（近 7 天合计里的 Claude Code 用量）
  - 本机 git 仓库的提交统计（代码增删行数），找哪些仓库见 find_repos()

用法: 飞书个性签名里放本服务 URL，链接预览卡片显示实时数字。
页面带 og:title 等元信息，签名预览渲染的就是这些实时数字。
菜单栏图标点开的图表页也在这个服务上：/chart 是页面，/data.json 是它的数据，
两者只允许本机访问。
"""
import calendar
import json
import sqlite3
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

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
CHART = HERE / "chart.html"
STATIC = HERE / "static"

_cache = {"ts": 0.0, "data": None}
_usage_cache = {"ts": 0.0, "data": None}


def q_all(sql: str, params=()):
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as con:
        return con.execute(sql, params).fetchall()


def q_one(sql: str, params=()):
    return q_all(sql, params)[0]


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


def git_daily(days: int) -> dict:
    """近 N 天各日代码增删行数 {日期: (提交数, 新增, 删除)}"""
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
    与 collect() 里的 SQL 是同一个窗口。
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
    窗口与 collect() 里的 SQL 一致。具体怎么读见上面两个函数。
    """
    root = CLAUDE if root is None else root  # 调用时才取，测试里换掉目录才管用
    first_day, mtime_from = window_start(days, now)
    items = claude_cli_items(root, first_day, mtime_from)
    items += claude_desktop_items(ledgers or CLAUDE_LEDGERS, first_day, mtime_from)
    return summarize(items, first_day, split)


def collect():
    today = q_one(
        "SELECT COUNT(*), COALESCE(SUM(computed_total_tokens), 0) "
        "FROM model_usage "
        "WHERE date(started_at/1000 + 28800, 'unixepoch') = date('now', '+8 hours')"
    )
    rows = q_all(
        f"SELECT date(started_at/1000 + {TZ}, 'unixepoch') AS d, "
        "COUNT(*), ROUND(SUM(computed_total_tokens)/1000000.0, 1) "
        f"FROM model_usage WHERE d >= date('now', '+8 hours', '-6 days') "
        "GROUP BY d ORDER BY d"
    )
    git = git_daily(7)
    days = []
    for d, reqs, total_m in rows:
        c, add, dele = git.get(d, [0, 0, 0])
        days.append({"date": d, "reqs": reqs, "total_m": total_m,
                     "commits": c, "add": add, "del": dele})
    week = {
        "reqs": sum(x["reqs"] for x in days),
        "total_m": round(sum(x["total_m"] for x in days), 1),
        "commits": sum(x["commits"] for x in days),
        "add": sum(x["add"] for x in days),
        "del": sum(x["del"] for x in days),
    }
    # 近 7 天合计把 Codex 和 Claude Code 算进来；今日和每日明细只有 ZCode
    for part in (codex_daily(7), claude_daily(7)):
        for reqs, total in part.values():
            week["reqs"] += reqs
            week["total_m"] += total / 1e6
    week["total_m"] = round(week["total_m"], 1)
    return {
        "today_reqs": today[0],
        "today_total_m": round(today[1] / 1e6, 1),
        "days": days,
        "week": week,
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


def usage_daily(now=None) -> dict:
    """近 USAGE_DAYS 天各工具各日的用量，缓存 CACHE_TTL 秒；给了 now 就不缓存，方便测试"""
    if now is not None:
        return collect_usage(USAGE_DAYS, now)
    if time.time() - _usage_cache["ts"] > CACHE_TTL or _usage_cache["data"] is None:
        _usage_cache["data"] = collect_usage(USAGE_DAYS)
        _usage_cache["ts"] = time.time()
    return _usage_cache["data"]


def chart_version() -> str:
    """chart.html 的版本号。页面发现它变了就重新加载自己，浮层里跟着换成新页面"""
    try:
        st = CHART.stat()
    except OSError:
        return ""
    return f"{int(st.st_mtime)}-{st.st_size}"


def fmt(n):
    return f"{n:,}"


def fmt_tokens(total_m):
    """token 总量（单位 M）：不足 1000M 显示 M，达到 1000M 换算成 B"""
    return f"{total_m:.1f}M" if total_m < 1000 else f"{total_m / 1000:.2f}B"


PAGE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{desc}">
<meta http-equiv="refresh" content="60">
<title>{title}</title>
<style>
body {{ font-family: -apple-system, "PingFang SC", sans-serif;
       background: #0f172a; color: #e2e8f0; margin: 0; }}
.wrap {{ max-width: 640px; margin: 0 auto; padding: 24px 16px; }}
h1 {{ font-size: 20px; margin: 0 0 4px; }}
.sub {{ color: #94a3b8; font-size: 13px; margin-bottom: 20px; }}
.cards {{ display: flex; gap: 12px; margin-bottom: 20px; }}
.card {{ flex: 1; background: #1e293b; border-radius: 12px; padding: 14px; }}
.card .v {{ font-size: 26px; font-weight: 700; color: #38bdf8; }}
.card .k {{ font-size: 12px; color: #94a3b8; margin-top: 2px; }}
table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
th, td {{ padding: 8px 6px; text-align: right; border-bottom: 1px solid #1e293b; }}
th {{ color: #94a3b8; font-weight: 500; }}
td:first-child, th:first-child {{ text-align: left; }}
.plus {{ color: #4ade80; }} .minus {{ color: #f87171; }}
.foot {{ color: #64748b; font-size: 12px; margin-top: 16px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>GLM Coding 实时用量</h1>
  <div class="sub">数据源：本机 ZCode model_usage + Codex、Claude Code 会话记录 + git 提交 · 刷新于 {updated}</div>
  <div class="cards">
    <div class="card"><div class="v">{today_reqs}</div><div class="k">今日调用次数</div></div>
    <div class="card"><div class="v">{today_tokens}</div><div class="k">今日 tokens 总量</div></div>
    <div class="card"><div class="v"><span class="plus">+{week_add_s}</span> <span class="minus">-{week_del_s}</span></div><div class="k">近7天代码增删</div></div>
  </div>
  <table>
    <tr><th>日期</th><th>调用次数</th><th>tokens</th><th>提交</th><th>+新增</th><th>-删除</th></tr>
    {rows}
  </table>
  <div class="foot">近 7 天合计（含 Codex、Claude Code）：{week_reqs} 次 · {week_tokens} tokens · {week_commits} 次提交</div>
</div>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.serve_panel()
        elif path in ("/data.json", "/chart") or path.startswith("/static/"):
            self.serve_chart(path)
        else:
            self.send_error(404, "not found")

    def send_bytes(self, body: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, target: Path, content_type: str):
        try:
            body = target.read_bytes()
        except OSError:
            self.send_error(404, "not found")
            return
        self.send_bytes(body, content_type)

    def serve_panel(self):
        try:
            d = get_data()
        except Exception as e:  # noqa: BLE001
            self.send_error(503, f"data unavailable: {e}")
            return
        rows = "\n".join(
            f"<tr><td>{x['date'][5:]}</td><td>{fmt(x['reqs'])}</td>"
            f"<td>{fmt_tokens(x['total_m'])}</td><td>{x['commits']}</td>"
            f"<td class='plus'>+{fmt(x['add'])}</td>"
            f"<td class='minus'>-{fmt(x['del'])}</td></tr>"
            for x in d["days"]
        )
        html_text = PAGE.format(
            title=f"GLM 今日 {fmt(d['today_reqs'])} 次 · {fmt_tokens(d['today_total_m'])} tokens",
            desc=f"近7天 {fmt(d['week']['reqs'])} 次 · {fmt_tokens(d['week']['total_m'])} tokens · 代码 +{fmt(d['week']['add'])}/-{fmt(d['week']['del'])}",
            today_reqs=fmt(d["today_reqs"]),
            today_tokens=fmt_tokens(d["today_total_m"]),
            week_add_s=fmt(d["week"]["add"]),
            week_del_s=fmt(d["week"]["del"]),
            week_reqs=fmt(d["week"]["reqs"]),
            week_tokens=fmt_tokens(d["week"]["total_m"]),
            week_commits=fmt(d["week"]["commits"]),
            rows=rows,
            updated=d["updated"],
        ).encode("utf-8")
        self.send_bytes(html_text, "text/html; charset=utf-8")

    def serve_chart(self, path):
        # 图表页只给本机看：面板对外没有鉴权，按天按工具的明细不跟着一起暴露
        if self.client_address[0] != "127.0.0.1":
            self.send_error(403, "the chart is only available on this Mac")
            return
        if path == "/data.json":
            try:
                payload = {**usage_daily(), "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "chart_version": chart_version()}
            except Exception as e:  # noqa: BLE001
                self.send_error(503, f"data unavailable: {e}")
                return
            self.send_bytes(json.dumps(payload).encode("utf-8"),
                            "application/json; charset=utf-8")
        elif path == "/chart":
            self.send_file(CHART, "text/html; charset=utf-8")
        else:
            target = STATIC / path[len("/static/"):]
            if target.parent != STATIC:  # 不许借路径读到 static 之外
                self.send_error(404, "not found")
                return
            types = {".js": "text/javascript; charset=utf-8",
                     ".css": "text/css; charset=utf-8"}
            self.send_file(target, types.get(target.suffix, "application/octet-stream"))

    def log_message(self, *args):  # 静默访问日志
        pass


if __name__ == "__main__":
    print(f"serving on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
