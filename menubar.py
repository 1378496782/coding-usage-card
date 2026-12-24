#!/usr/bin/env python3
"""菜单栏图标的数据脚本

配合 SwiftBar 使用：菜单栏常驻今日 tokens，左键点图标直接弹出图表页，右键是菜单，
只放图表里没有的内容。数字和签名卡、图表页同源：优先直接取图表页服务的缓存，
两边严格同一个数；服务没在跑（重启中、手动停了）就退回自己算，图标照常，只是左键没东西可弹。

配了控制台地址和登录态（见 gateway.py）的话，标题后面再跟一个账面余额，右键菜单里多一段
“GLM 网关额度”，账面余额和已用额度都有；再往下一段“模型可用性”，盯着的几个模型近 5 分钟、
近 60 分钟的可用性各一行。没配就没有这两段，和以前一样。

标题最前面的图标跟着图表页选的皮肤走（闪电、篮球、面具），见 skins.py。

安装:
  1. brew install --cask swiftbar，打开一次，在设置里看它的插件目录
  2. 在插件目录里放一个 ai-usage.5m.sh，文件名里的 5m 是刷新间隔，内容三行:
       #!/bin/bash
       DIR="$HOME/Projects/coding-usage-card"
       exec "$DIR/.venv/bin/python" -B "$DIR/menubar.py"
  3. open "swiftbar://refreshallplugins"

直接运行本脚本 = 预览给 SwiftBar 的内容，stdout 就是它的格式。
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gateway
import server
import skins

MONO = "font=Menlo size=13"  # 等宽字体，明细的列才对得齐
DIM = "color=#6E6E73,#98989D"  # 浅色、深色外观各一个灰
RED = "color=#D70015,#FF453A"  # 浅色、深色外观各一个红，余额不足、登录态失效时用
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
USAGE_DAYS = 2  # 本地兜底算今日数时的窗口：连昨天一起取，免得卡在换天的边界上


def clean_title(text, limit=30):
    """会话标题：去掉 SwiftBar 有含义的字符，并截短"""
    text = " ".join(str(text).split()).replace("|", "/").lstrip("-")
    if not text:
        return "(无标题)"
    return text if len(text) <= limit else text[:limit - 1] + "…"


def fetch_usage(timeout=2):
    """图表页服务的缓存，返回 /data.json 的内容

    优先走这里：数字和页面严格同一个数，也省得再读一遍会话文件。服务没起就抛
    异常，build() 退回本地现算。今天那格的形状和 collect_usage() 一致，
    today_total_m() 两边通吃。
    """
    url = f"http://127.0.0.1:{server.PORT}/data.json"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


def today_total_m(usage):
    """今日三个工具的 token 合计（M），输入是 fetch_usage() 或 collect_usage() 的结果

    每天的记录是 [调用数, 非缓存输入, 缓存读, 缓存写, 输出]，第一项不是 token，要去掉。
    """
    today = usage["days"][-1]
    return sum(sum(rows.get(today, ())[1:]) for rows in usage["usage"].values()) / 1e6


def clock(stamp):
    """额度接口给的“年-月-日 时:分:秒”：今天的只留时分，不是今天的带上月日"""
    date, moment = stamp.split()
    return moment[:5] if date == time.strftime("%Y-%m-%d") else f"{date[5:]} {moment[:5]}"


def quota_rows(quota, stale=False):
    """账面余额、已用额度两行。余额不足时账面余额那行标红；stale 为真时两行都变灰（数是旧的）"""
    dim = f"{MONO} {DIM}".rstrip()
    remain = dim if stale else (f"{MONO} {RED}" if quota["remain"] < gateway.LOW_BALANCE else MONO)
    return [f"账面余额 {gateway.money(quota['remain']):>9} | {remain}",
            f"已用额度 {gateway.money(quota['used']):>9} | {dim if stale else MONO}"]


def quota_lines(quota):
    """菜单里“GLM 网关额度”那一段，开头是分隔线。没配登录态时是空的，这一段不出现

    输入是 gateway.current() 的结果。stale 是这次没拿到、数还是上一次的，整段变灰并说明
    原因；expired 是登录态失效，标红提醒重新导入。
    """
    state = quota.get("state")
    if state not in ("ok", "stale", "expired"):  # 没配登录态，或者 gateway.current() 自己出了岔子
        return []
    link = f"打开控制台 | href={gateway.dashboard()}"
    if state == "expired":
        return ["---", f"GLM 网关额度 · 登录态失效，按 README 重新登录 | {RED}", link]
    rows = quota_rows(quota, stale=state == "stale") if "remain" in quota else []
    if state == "stale":
        head = (f"GLM 网关额度 · 没拿到新的（{quota.get('reason')}），下面是 {clock(quota['updated'])} 的数"
                if rows else f"GLM 网关额度 · 暂时拿不到（{quota.get('reason')}）")
        return ["---", f"{head} | {DIM}", *rows, link]
    return ["---", f"GLM 网关额度 · 更新于 {clock(quota['updated'])}", *rows, link]


def live_lines(stats):
    """菜单里“模型可用性”那一段，开头是分隔线。没配登录态、登录态失效、还没拿到过时是空的，这一段不出现

    输入是 gateway.stats() 的结果。盯着的模型每个一行：近 5 分钟、近 60 分钟的可用性，有一个低于 75%
    整行标红，那个窗口里没有请求的写 —。这次没换成新的（stale）时整段变灰，抬头里写明原因和数是几点的；
    登录态失效时额度那一段已经标红提示了，这里不重复。
    """
    live = stats.get("live")
    if not isinstance(live, dict):
        return []
    stale = live.get("state") == "stale"
    head = (f"模型可用性 · 没拿到新的（{stats.get('reason')}），下面是 {clock(live['updated'])} 的数"
            if stale else f"模型可用性 · 近 5 分钟 / 近 60 分钟 · 更新于 {clock(live['updated'])}")
    rows = []
    for name, value in live["models"].items():
        m5, m60 = (value or {}).get("m5"), (value or {}).get("m60")
        low = any(v is not None and v < gateway.LOW_AVAILABILITY for v in (m5, m60))
        rows.append(f"{name:<24}{gateway.avail_text(m5)} {gateway.avail_text(m60)}"
                    f" | {(MONO + ' ' + (DIM if stale else RED if low else '')).rstrip()}")
    return ["---", f"{head} | {DIM}" if stale else head, *rows]


def build():
    fmt = server.fmt_tokens
    try:  # 服务在跑就用它的缓存，和图表页严格同源；没起就自己算，图标不依赖服务
        data = fetch_usage()
    except Exception:  # noqa: BLE001
        data = server.collect_usage(USAGE_DAYS)
    total_m = today_total_m(data)
    commits, add, dele = server.week_code()  # 和签名卡同一个窗口、同一份缓存

    # 服务那份带 updated（数据算出来的时刻，"年-月-日 时:分:秒"），本地现算没有，
    # 就退回脚本运行时刻；只留 时:分
    updated = (data.get("updated") or time.strftime("%H:%M")).split()[-1][:5]
    try:  # 网关额度在另一台服务上，拿不到不影响下面几块
        quota = gateway.current()
    except Exception:  # noqa: BLE001
        quota = {}
    try:  # 盯着的模型的可用性也在那上面，同理
        live = live_lines(gateway.stats())
    except Exception:  # noqa: BLE001
        live = []
    balance = quota.get("remain")
    shown = f" · {gateway.money(balance)}" if balance is not None else ""
    # 余额不足才标红，而且数得是刚拿到的：断网时顶着的旧数不变红
    low = f" {RED}" if balance is not None and quota.get("state") == "ok" and balance < gateway.LOW_BALANCE else ""
    try:  # 标题的图标跟着图表页选的皮肤走（闪电、篮球、面具）；读不到就用默认的闪电
        icon = skins.current()["icon"]
    except Exception:  # noqa: BLE001
        icon = skins.DEFAULT["icon"]
    lines = [f"{icon} {fmt(total_m)}{shown} | {CHART}{low}", "---",
             f"左键看图表 · 更新于 {updated} | {DIM}", *quota_lines(quota), *live]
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
