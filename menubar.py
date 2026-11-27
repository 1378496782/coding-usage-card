#!/usr/bin/env python3
"""菜单栏图标的数据脚本

配合 SwiftBar 使用：菜单栏常驻今日 tokens，左键点图标直接弹出图表页，右键是菜单，
只放图表里没有的内容。数字和签名卡、图表页同源，直接复用 server.py 的采集逻辑。
它自己算数，不经过图表页那个服务：图表页停了，图标和右键菜单照常，只是左键没东西可弹。

安装:
  1. brew install --cask swiftbar，打开一次，在设置里看它的插件目录
  2. 在插件目录里放一个 ai-usage.20m.sh，文件名里的 20m 是刷新间隔，内容三行:
       #!/bin/bash
       DIR="$HOME/Projects/coding-usage-card"
       exec "$DIR/.venv/bin/python" -B "$DIR/menubar.py"
  3. open "swiftbar://refreshallplugins"

直接运行本脚本 = 预览给 SwiftBar 的内容，stdout 就是它的格式。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import server

MONO = "font=Menlo size=13"  # 等宽字体，明细的列才对得齐
DIM = "color=#6E6E73,#98989D"  # 浅色、深色外观各一个灰
# 标题行带 href 和 webview=true：SwiftBar 2.1.1 左键点图标执行的就是标题行上的动作，
# 于是左键直接弹出图表页，不用先开菜单再点一行；右键仍然是菜单。
# webviewh 是整个浮层的高度：SwiftBar 2.1.1 在网页上面还有一条 32 像素的标题栏
# （“SwiftBar: 插件名”），所以比页面设计的高度 760 多给 32
CHART = (f"href=http://127.0.0.1:{server.PORT}/chart "
         "webview=true webvieww=1280 webviewh=792")
SQL_SESSIONS = (
    "SELECT COALESCE(s.title, ''), COUNT(*), SUM(u.computed_total_tokens) "
    "FROM model_usage u LEFT JOIN session s ON s.id = u.session_id "
    f"WHERE date(u.started_at/1000 + {server.TZ}, 'unixepoch') = date('now', '+8 hours') "
    "GROUP BY u.session_id ORDER BY 3 DESC LIMIT 6"
)
USAGE_DAYS = 2  # 图标上只要今天的数。连昨天一起取，免得卡在换天的边界上


def clean_title(text, limit=30):
    """会话标题：去掉 SwiftBar 有含义的字符，并截短"""
    text = " ".join(str(text).split()).replace("|", "/").lstrip("-")
    if not text:
        return "(无标题)"
    return text if len(text) <= limit else text[:limit - 1] + "…"


def today_total_m(usage):
    """今日三个工具的 token 合计（M），输入是 server.collect_usage() 的结果

    每天的记录是 [调用数, 非缓存输入, 缓存读, 缓存写, 输出]，第一项不是 token，要去掉。
    """
    today = usage["days"][-1]
    return sum(sum(rows.get(today, ())[1:]) for rows in usage["usage"].values()) / 1e6


def code_week():
    """近 7 天的代码行数 (提交数, 新增, 删除)，窗口和签名卡一样：今天和前 6 个自然日"""
    first_day, _ = server.window_start(7)
    since = time.strftime("%Y-%m-%d", time.gmtime(first_day * 86400))
    commits = add = dele = 0
    for day, (c, a, d) in server.git_daily(7).items():  # 结果缓存半小时，见 server.git_daily
        if day >= since:
            commits, add, dele = commits + c, add + a, dele + d
    return commits, add, dele


def build():
    fmt = server.fmt_tokens
    # 只取最近两天。以前用的是图表页那份 30 天的数据，每次都要读几百个会话文件，
    # 而图标只用得上今天这一格
    total_m = today_total_m(server.collect_usage(USAGE_DAYS))
    commits, add, dele = code_week()

    lines = [f":bolt.fill: {fmt(total_m)} | {CHART}", "---",
             f"左键看图表 · 更新于 {time.strftime('%H:%M')} | {DIM}"]
    try:  # 这一块读不到不影响下面的
        lines += ["---", "今天最费 token 的会话 · ZCode"]
        for i, (title, _, tokens) in enumerate(server.q_all(SQL_SESSIONS), 1):
            lines.append(f"--{i}. {fmt(tokens / 1e6):<7}{clean_title(title)} | {MONO}")
    except Exception:  # noqa: BLE001
        pass

    lines += ["---",
              f"代码近 7 天  +{add:,} / -{dele:,} 行 · {commits} 次提交",
              f"在浏览器里打开图表 | href=http://127.0.0.1:{server.PORT}/chart",
              "刷新 | refresh=true"]
    return lines


def main():
    sys.stdout.reconfigure(encoding="utf-8")  # SwiftBar 启动脚本时没有 locale
    try:
        lines = build()
    except Exception as e:  # noqa: BLE001
        lines = [f":bolt.fill: 读取失败 | {CHART}", "---",
                 f"用量读取失败（{type(e).__name__}）",
                 f"打开图表页 | href=http://127.0.0.1:{server.PORT}/chart"]
    print("\n".join(lines))


if __name__ == "__main__":
    main()
