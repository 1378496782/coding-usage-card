#!/usr/bin/env python3
"""菜单栏图标的数据脚本

配合 SwiftBar 使用：菜单栏常驻今日 tokens，点开是明细，最上面一行能弹出图表页。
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


def per_day(usage):
    """{来源: {日期: (次数, M)}}，由 server.usage_daily() 的结果换算"""
    return {s: {k: (v[0], sum(v[1:]) / 1e6) for k, v in rows.items()}
            for s, rows in usage["usage"].items()}


def build():
    d = server.get_data()
    fmt = server.fmt_tokens
    usage = server.usage_daily()  # 和图表页是同一份数据，两边的数不会对不上
    names = usage["tools"]
    per_source = per_day(usage)
    # [(日期, {来源: (次数, M)})]，新的在前，只取近 DAYS 天
    days = [(date, {s: per_source[s].get(date, (0, 0.0)) for s in names})
            for date in reversed(usage["days"][-DAYS:])]

    def total(per):  # 各来源的 M 相加
        return sum(per[s][1] for s in names)

    def calls(per):  # 各来源的次数相加
        return sum(per[s][0] for s in names)

    def parts(per):
        return " · ".join(f"{s} {fmt(per[s][1])}" for s in names)

    today, yesterday = days[0][1], days[1][1]
    # 带 href 和 webview=true 的行，点了由 SwiftBar 在图标下方弹出网页浮层
    lines = [f":bolt.fill: {fmt(total(today))}", "---",
             f":chart.bar.fill: 用量图表 | href=http://127.0.0.1:{server.PORT}/chart "
             f"webview=true webvieww=1040 webviewh=700",
             "---",
             f"{' + '.join(names)} 用量 · 更新于 {d['updated'][11:16]} | {DIM}"]
    for label, per in (("今日", today), ("昨日", yesterday)):
        lines.append(f"{row([label, fmt(total(per)), parts(per)], [len(label), 7, 44])} | {MONO}")
    week = d["week"]
    lines.append(row(["近 7 天", fmt(week["total_m"]), f"{week['reqs']:,} 次"],
                     [len("近 7 天"), 7, 9]) + f" | {MONO}")

    lines += ["---", "来源 · 近 7 天"]
    for name in names:
        lines.append(row(["--" + name, fmt(sum(x[1][name][1] for x in days)),
                          f"{sum(x[1][name][0] for x in days):,}"], [8, 7, 7]) + f" | {MONO}")

    lines += ["---", "按天 · 北京时间"]
    widths = [7] * (len(names) + 3)
    lines.append(row(["--日期", "合计", *names, "次数"], widths) + f" | {MONO}")
    for date, per in days:
        lines.append(row(["--" + date[5:], fmt(total(per)), *[fmt(per[s][1]) for s in names],
                          f"{calls(per):,}"], widths) + f" | {MONO}")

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
