#!/usr/bin/env python3
"""菜单栏图标的数据脚本

配合 SwiftBar 使用：菜单栏常驻今日 tokens，点开是明细。
数字与网页面板、签名卡同源，直接复用 server.py 的采集逻辑。

安装:
  1. brew install --cask swiftbar，打开一次，在设置里看它的插件目录
  2. 在插件目录里放一个 glm-usage.1m.sh，文件名里的 1m 是刷新间隔，内容三行:
       #!/bin/bash
       DIR="$HOME/Projects/coding-usage-card"
       exec "$DIR/.venv/bin/python" -B "$DIR/menubar.py"
  3. open "swiftbar://refreshallplugins"

直接运行本脚本 = 预览菜单内容，stdout 就是给 SwiftBar 的格式。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import server

DAYS = 7
MONO = "font=Menlo size=13"  # 等宽字体，明细的列才对得齐
DIM = "color=#6E6E73,#98989D"  # 浅色、深色外观各一个灰
SQL_MODELS = (
    "SELECT model_id, COUNT(*), SUM(computed_total_tokens) FROM model_usage "
    f"WHERE date(started_at/1000 + {server.TZ}, 'unixepoch') "
    f"    >= date('now', '+8 hours', '-{DAYS - 1} days') "
    "GROUP BY model_id COLLATE NOCASE ORDER BY 3 DESC"
)
SQL_SESSIONS = (
    "SELECT COALESCE(s.title, ''), COUNT(*), SUM(u.computed_total_tokens) "
    "FROM model_usage u LEFT JOIN session s ON s.id = u.session_id "
    f"WHERE date(u.started_at/1000 + {server.TZ}, 'unixepoch') = date('now', '+8 hours') "
    "GROUP BY u.session_id ORDER BY 3 DESC LIMIT 6"
)


def last_days(n):
    """最近 n 天的日期，新的在前（北京时间）"""
    today_no = int((time.time() + server.TZ) // 86400)
    return [time.strftime("%Y-%m-%d", time.gmtime((today_no - i) * 86400))
            for i in range(n)]


def row(cells, widths):
    """拼一行明细：第一列靠左，其余右对齐，等宽字体下列才对得齐"""
    first, *rest = cells
    line = str(first).ljust(widths[0]) + "  "
    return (line + "  ".join(str(c).rjust(w) for c, w in zip(rest, widths[1:]))).rstrip()


def clean_title(text, limit=30):
    """会话标题：去掉 SwiftBar 有含义的字符，并截短"""
    text = " ".join(str(text).split()).replace("|", "/").lstrip("-")
    if not text:
        return "(无标题)"
    return text if len(text) <= limit else text[:limit - 1] + "…"


def build():
    d = server.get_data()
    codex = server.codex_daily(DAYS)
    zcode = {x["date"]: x for x in d["days"]}
    # (日期, ZCode 次数, ZCode M, Codex 次数, Codex M)，新的在前
    days = []
    for date in last_days(DAYS):
        z, c = zcode.get(date), codex.get(date, [0, 0])
        days.append((date, z["reqs"] if z else 0, z["total_m"] if z else 0.0,
                     c[0], c[1] / 1e6))
    # (名称, 次数, M)
    sources = [("ZCode", sum(x[1] for x in days), round(sum(x[2] for x in days), 1)),
               ("Codex", sum(x[3] for x in days), round(sum(x[4] for x in days), 1))]

    def brief(label, x):
        return row([label, server.fmt_tokens(x[2] + x[4]),
                    f"ZCode {server.fmt_tokens(x[2])} · Codex {server.fmt_tokens(x[4])}"],
                   [len(label), 7, 30])

    fmt = server.fmt_tokens
    today, yesterday = days[0], days[1]
    lines = [f":bolt.fill: {fmt(today[2] + today[4])}", "---",
             f"ZCode + Codex 用量 · 更新于 {d['updated'][11:16]} | {DIM}"]
    for label, x in (("今日", today), ("昨日", yesterday)):
        lines.append(f"{brief(label, x)} | {MONO}")
    week = d["week"]
    lines.append(row(["近 7 天", fmt(week["total_m"]), f"{week['reqs']:,} 次"],
                     [len("近 7 天"), 7, 9]) + f" | {MONO}")

    lines += ["---", "来源 · 近 7 天"]
    for name, reqs, m in sources:
        lines.append(row(["--" + name, fmt(m), f"{reqs:,}"], [8, 7, 7]) + f" | {MONO}")

    lines += ["---", "按天 · 北京时间"]
    widths = [7, 7, 7, 7, 7]
    lines.append(row(["--日期", "合计", "ZCode", "Codex", "次数"], widths) + f" | {MONO}")
    for x in days:
        lines.append(row(["--" + x[0][5:], fmt(x[2] + x[4]), fmt(x[2]), fmt(x[4]),
                          f"{x[1] + x[3]:,}"], widths) + f" | {MONO}")

    try:  # 下面两块读不到不影响上面的
        lines += ["---", f"按模型 · 近 7 天 · ZCode"]
        for model, reqs, tokens in server.q_all(SQL_MODELS):
            lines.append(row(["--" + model, fmt(tokens / 1e6), f"{reqs:,}"],
                             [22, 7, 7]) + f" | {MONO}")
        lines += ["---", "今天最费 token 的会话 · ZCode"]
        for i, (title, _, tokens) in enumerate(server.q_all(SQL_SESSIONS), 1):
            lines.append(f"--{i}. {fmt(tokens / 1e6):<7}{clean_title(title)} | {MONO}")
    except Exception:  # noqa: BLE001
        pass

    lines += ["---",
              f"代码近 7 天  +{week['add']:,} / -{week['del']:,} 行 · {week['commits']} 次提交",
              f"打开完整面板 | href=http://127.0.0.1:{server.PORT}/",
              "刷新 | refresh=true"]
    return lines


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # SwiftBar 启动脚本时没有 locale
    try:
        lines = build()
    except Exception as e:  # noqa: BLE001
        lines = [":bolt.fill: 读取失败", "---",
                 f"用量读取失败（{type(e).__name__}），点下面打开面板看完整报错",
                 f"打开面板 | href=http://127.0.0.1:{server.PORT}/"]
    print("\n".join(lines))


if __name__ == "__main__":
    main()
