#!/usr/bin/env python3
"""GLM Coding 用量实时卡片服务

数据源:
  - ~/.zcode/cli/db/db.sqlite 的 model_usage 表（调用次数 / token 总量）
  - ~/.codex 下的 Codex 会话记录（近 7 天合计里的 Codex 用量）
  - 本机 git 仓库的提交统计（代码增删行数），找哪些仓库见 find_repos()

用法: 飞书个性签名里放本服务 URL，链接预览卡片显示实时数字。
页面带 og:title 等元信息，签名预览渲染的就是这些实时数字。
"""
import calendar
import json
import sqlite3
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DB = Path.home() / ".zcode/cli/db/db.sqlite"
CODEX = Path.home() / ".codex"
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

_cache = {"ts": 0.0, "data": None}


def q_all(sql: str):
    with sqlite3.connect(f"file:{DB}?mode=ro", uri=True) as con:
        return con.execute(sql).fetchall()


def q_one(sql: str):
    return q_all(sql)[0]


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


def codex_daily(days: int, root: Path = CODEX, now=None) -> dict:
    """Codex 近 N 天各日用量 {日期: [请求次数, token 合计]}

    每次模型请求在会话文件里记一行 token_usage_record，usage.total_tokens 是
    输入（含缓存）+ 输出，与 model_usage 的 computed_total_tokens 同口径。
    同文件里的 token_count 事件会把同一次请求重复上报，不能用。
    文件内时间戳是 UTC，这里按 UTC+8 归天，窗口与 collect() 里的 SQL 一致。
    """
    now = time.time() if now is None else now
    first_day = int((now + TZ) // 86400) - days + 1  # 窗口第一天（UTC+8）
    mtime_from = first_day * 86400 - TZ - 120  # 只读窗口开始之后有写入的文件
    stats: dict[str, list] = {}
    seen: set = set()  # response_id，同一次请求记了两行也只算一次
    for sub in ("sessions", "archived_sessions"):
        for path in (root / sub).rglob("*.jsonl"):
            try:
                if path.stat().st_mtime < mtime_from:
                    continue
                with path.open("rb") as fh:
                    for line in fh:
                        if b'"token_usage_record"' not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:  # 末行可能正在写入
                            continue
                        if rec.get("type") != "token_usage_record":
                            continue
                        payload = rec["payload"]
                        rid = payload.get("response_id")
                        ts = calendar.timegm(
                            time.strptime(rec["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
                        day_no = int((ts + TZ) // 86400)
                        if day_no < first_day or (rid and rid in seen):
                            continue
                        if rid:
                            seen.add(rid)
                        day = time.strftime("%Y-%m-%d", time.gmtime(day_no * 86400))
                        stats.setdefault(day, [0, 0])
                        stats[day][0] += 1
                        stats[day][1] += payload["usage"]["total_tokens"] or 0
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return stats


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
    # 近 7 天合计把 Codex 算进来；今日和每日明细只有 ZCode
    for reqs, total in codex_daily(7).values():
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
  <div class="sub">数据源：本机 ZCode model_usage + Codex 会话记录 + git 提交 · 刷新于 {updated}</div>
  <div class="cards">
    <div class="card"><div class="v">{today_reqs}</div><div class="k">今日调用次数</div></div>
    <div class="card"><div class="v">{today_tokens}</div><div class="k">今日 tokens 总量</div></div>
    <div class="card"><div class="v"><span class="plus">+{week_add_s}</span> <span class="minus">-{week_del_s}</span></div><div class="k">近7天代码增删</div></div>
  </div>
  <table>
    <tr><th>日期</th><th>调用次数</th><th>tokens</th><th>提交</th><th>+新增</th><th>-删除</th></tr>
    {rows}
  </table>
  <div class="foot">近 7 天合计（含 Codex）：{week_reqs} 次 · {week_tokens} tokens · {week_commits} 次提交</div>
</div>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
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
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_text)))
        self.end_headers()
        self.wfile.write(html_text)

    def log_message(self, *args):  # 静默访问日志
        pass


if __name__ == "__main__":
    print(f"serving on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
