#!/usr/bin/env python3
"""GLM 网关控制台上的额度：账面余额、已用额度，以及今天用掉了多少

菜单栏图标和图表页的「今日」用。数和控制台首页（地址栏是 <控制台>/<组名>/dashboard）是
同一个接口出来的：
  POST <控制台>/api/v1/usage/quota-summary
                                summary.remain 是账面余额，summary.totalUsed 是已用额度
  POST <控制台>/api/v1/usage/timeseries
                                按北京时间的自然日分桶，今天这一桶的 usedQuota 就是今日已用，
                                和控制台「用量」页是同一个数
  POST <控制台>/api/v1/stats/usage-rollup
                                按模型的金额，图表页的排行和「今天的模型」每行后面标的美元数
  POST <控制台>/api/v1/stats/requests
                                盯着的那几个模型近 5 分钟、近 60 分钟的可用性

按模型的金额和可用性记在另外两个缓存文件里，和额度分开过期（金额每 10 分钟汇总一批，可用性是实时的），
见 fetch_stats()。金额是网关按你的账号记的，不只是这台 Mac；没走网关的模型（ZCode 里的 GLM 系列）没有。

管理接口只认控制台登录后签发的登录态（飞书登录），推理用的 sk- 密钥不行。登录态是两个令牌，
2026-11-29 实测的时间如下：
  accessToken   每次请求都带着，登录后 24 小时过期
  refreshToken  拿它换一对新的：POST <登录服务>/api/v3/user/refresh。登录服务和控制台不是
                同一台主机，一般是内网地址。它要到 accessToken 过期前半小时才生效，到登录后
                30 天过期；生效前拿去换会被拒

控制台和登录服务的地址每个平台都不一样，不写在这里，放在同目录的 .env 里（GATEWAY_URL、
GATEWAY_MANAGEMENT_URL，样例见 .env.example）。

两个令牌都在控制台那一页的浏览器 localStorage 里，拷出来存进 SESSION，文件只有本人可读：

  1. 浏览器开一个无痕窗口打开控制台首页，登录。单独登录一次：脚本换令牌时动的是这一份，
     平时浏览器里那一份不受影响
  2. 在那一页的开发者工具 Console 里执行：
       copy(JSON.stringify({accessToken: localStorage.accessToken, refreshToken: localStorage.refreshToken}))
  3. 回终端运行  .venv/bin/python gateway.py --login   读剪贴板，存进 SESSION，再清空剪贴板
  4. 关掉无痕窗口

之后 accessToken 快过期时这里自己换，一天一次。登录态彻底不能用了（30 天到期、被服务端拒），
菜单里会标红提示，照上面再来一遍。不想要这个功能，删掉 SESSION 就行，图标回到没有它的样子。

直接运行本脚本 = 查一次并打印。
"""
import base64
import datetime
import errno
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

GROUP = "default"  # 控制台地址里主机后面那一段（/default/dashboard），额度按组算
HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"  # 控制台和登录服务的地址放这儿，只放本机，不进 git
SESSION = HERE / ".cache" / "gateway-session.json"  # 登录态
CACHE = HERE / ".cache" / "gateway-quota.json"  # 上一次拿到的数，这次没拿到时顶着用
COST_CACHE = HERE / ".cache" / "gateway-cost.json"  # 上一次拿到的按模型金额，见 model_cost()
LIVE_CACHE = HERE / ".cache" / "gateway-live.json"  # 上一次拿到的可用性，见 availability()
LOCK = HERE / ".cache" / "gateway-session.lock"  # 换令牌时的锁，见 exclusive()
TIMEOUT = 3  # 秒，一次请求最多等这么久
BUDGET = 6  # 秒。金额和可用性一共五个请求，加起来最多等这么久，见 fetch_stats()
UNIT = 1e9  # 接口里的金额以十亿分之一美元计数
LOW_BALANCE = 50  # 账面余额（美元）低于它，菜单栏图标标红
LOW_AVAILABILITY = 0.75  # 可用性低于它标红，控制台「模型实时指标」页也是这条线
COST_TTL = 600  # 秒。金额和已用额度是同一套汇总，每 10 分钟更新一批，过了这么久再查
LIVE_TTL = 30  # 秒。可用性是实时的，控制台那个页面也是每 30 秒刷一次
WINDOWS = (1, 7, 30)  # 金额按今天、近 7 天、近 30 天各查一次，对应图表页「今天的模型」和排行的两个区间
WATCH = ("claude-opus-5-6", "claude-sonnet-5-6", "gpt-6.3-astra", "gpt-6.3-astra-azure", "gpt-6.3-astra-openai")
EXPIRING = 60  # accessToken 离过期不到这么多秒，就先换了再用
BEIJING = datetime.timezone(datetime.timedelta(hours=8))  # 控制台按北京时间归天，和 server.py 的 TZ 一致


def load_env(path=ENV):
    """把 KEY=VALUE 一行一个的文件读进环境变量，环境里已经有的一样不覆盖

    读法和 feishu_link_preview.py 一样。没配的人没有这个文件，跳过。
    """
    for line in path.read_text(encoding="utf-8").splitlines() if path.exists() else []:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def addresses():
    """(控制台的地址, 登录服务的地址)，来自环境变量 GATEWAY_URL、GATEWAY_MANAGEMENT_URL

    去掉末尾的斜杠，后面拼路径用。没填的是空串。
    """
    def strip(name):
        return os.environ.get(name, "").strip().rstrip("/")

    return strip("GATEWAY_URL"), strip("GATEWAY_MANAGEMENT_URL")


load_env()
BASE, MANAGEMENT = addresses()
# 换登录态的接口不在控制台那台上，在登录服务那台上（发到控制台那边是 405），所以是两个地址。
# 登录服务一般是内网地址，不在那个网络里时换不了，见 refresh() 对这种情况的处理

OPENER = urllib.request.build_opener()  # 代理设置照系统的来


class GatewayError(Exception):
    """拿不到额度。state 是给菜单栏看的原因"""
    state = "stale"  # 这次没拿到，数只能用上一次的


class NotConfigured(GatewayError):
    state = "unconfigured"  # 还没有登录态


class SessionExpired(GatewayError):
    state = "expired"  # 登录态失效，要重新 --login


def unreachable(e, what):
    """连接层的异常换成 GatewayError，超时的话在消息里说明（socket.timeout 在 3.9 里还不是 TimeoutError）"""
    timed_out = isinstance(e, (TimeoutError, socket.timeout))
    return GatewayError(f"连不上{what}，超时" if timed_out else f"连不上{what}")


def post(path, token, body, timeout=TIMEOUT, base=None):
    """带登录态发一个 POST，返回接口给的 JSON。不给 base 就是网关（BASE）

    接口回 4xx/5xx 抛 HTTPError（状态码在 e.code），连不上、超时抛 OSError。怎么处理
    看是哪个接口，交给调用方，这里不替它们转成 GatewayError。
    """
    req = urllib.request.Request(
        (BASE if base is None else base) + path, data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "User-Agent": "coding-usage-card"},
        method="POST")
    with OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def claims(token):
    """accessToken、refreshToken 都是 JWT，返回第二段里的内容（字典）；不是这个样子返回 None

    只读不验签，验签是服务端的事。accessToken 里是 sub、exp 等；refreshToken 里还有 nbf，
    见 refresh()。
    """
    try:
        part = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return payload if isinstance(payload, dict) else None
    except (AttributeError, IndexError, ValueError, TypeError):
        return None


def expires_at(token):
    """accessToken 的过期时刻（Unix 时间戳），读不出来返回 None，当成不知道什么时候过期"""
    exp = (claims(token) or {}).get("exp")
    return float(exp) if isinstance(exp, (int, float)) else None


def units(value):
    """接口里的金额 -> 十亿分之一美元的整数

    接口给的是整数（字符串）。别的写法（小数、浮点数）一律抛 ValueError，由调用方当成
    没拿到：认不出来的数宁可不出，也不能当成 0 美元显示出去。int() 对浮点数是直接截断的，
    所以要在转之前就拒掉。
    """
    if isinstance(value, float):
        raise ValueError("金额不是整数")
    return int(value)


def dollars(value):
    """接口里的金额 -> 美元，保留两位小数"""
    return round(units(value) / UNIT, 2)


def money(amount):
    """美元数 -> $239.25 这样的写法，负数写成 -$12.34"""
    return ("-$" if amount < 0 else "$") + f"{abs(amount):,.2f}"


def share(value):
    """可用性 -> 0~1 的小数。不是 0~1 之间的数（缺数、字符串、越界）返回 None，当成这个窗口里没有请求"""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1:
        return float(value)
    return None


def cost_row(row):
    """按模型金额接口的一行 -> {"usd", "requests", "failed"}（美元、次、次）。认不出来的返回 None，这个模型不标金额"""
    try:
        return {"usd": dollars(row["usedQuota"]), "requests": units(row["requestCount"]),
                "failed": units(row["failedCount"])}
    except (ValueError, KeyError, TypeError):
        return None


def live_row(row):
    """可用性接口的一行 -> (模型名的小写, 可用性)。认不出来的行返回 None：没有模型名，或者可用性不是 0~1 的数也不是空"""
    if not isinstance(row, dict) or not isinstance(row.get("model"), str):
        return None
    value = row.get("availability")
    if value is not None and share(value) is None:
        return None
    return row["model"].strip().lower(), share(value)


def age_of(path):
    """一个缓存文件是多久以前写的（秒）。还没有这个文件是无穷大"""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return float("inf")


def dashboard():
    """控制台首页，菜单里“打开控制台”的去处"""
    return f"{BASE}/{GROUP}/dashboard"


def _save(path: Path, data, mode):
    """写一个 JSON 文件：先写临时文件再改名，别的进程不会读到写了一半的"""
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + ".tmp")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    os.fchmod(fd, mode)  # 临时文件是上次留下的时，os.open 给的权限不生效
    with os.fdopen(fd, "w", encoding="utf-8") as fh:  # 从这儿起 fd 归它管，出错它自己会关
        json.dump(data, fh)
    pending.replace(path)


def read_session():
    """登录态 {accessToken, refreshToken}。没有，或者读不出来，返回 None，当成没配置"""
    try:
        data = json.loads(SESSION.read_text(encoding="utf-8"))
        session = {key: data[key].strip() for key in ("accessToken", "refreshToken")}
        return session if all(session.values()) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def write_session(session):
    """登录态写盘，只有本人可读"""
    _save(SESSION, session, 0o600)


def read_cache():
    """上一次拿到的 {"remain", "used", "today_used", "updated"}，没有或坏了返回 {}

    today_used 是后来加的，旧缓存里没有，缺了就是 None（今天这次没拿到）。
    """
    try:
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        return {"remain": data["remain"], "used": data["used"], "updated": data["updated"],
                "today_used": data.get("today_used")}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def day_range(days, now=None):
    """今天和前面几天一共 days 天的 [起, 止)，按北京时间，写成接口要的 ISO 时间。止是明天 0 点，不含在内

    控制台前端也是这么算的：start 是第一天 0 点，end 是明天 0 点（2026-12-01 读它的
    utils 包；2026-12-23 实测按模型的金额接口也收这种带 +08:00 的写法）。给了 now（Unix
    时间戳）就是那一刻所在的这一天往前数，测试用。
    """
    today = datetime.datetime.fromtimestamp(time.time() if now is None else now, BEIJING).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return ((today - datetime.timedelta(days=days - 1)).isoformat(),
            (today + datetime.timedelta(days=1)).isoformat())


def today_range(now=None):
    """今天这个自然日的 [起, 止)，见 day_range()"""
    return day_range(1, now)


def watched():
    """要盯着可用性的模型，名字照控制台里的写法。.env 里的 WATCH_MODELS 用逗号隔开，没填就是 WATCH 这几个"""
    names = [name.strip() for name in os.environ.get("WATCH_MODELS", "").replace("，", ",").split(",")]
    return tuple(name for name in names if name) or WATCH


@contextmanager
def exclusive(timeout=10):
    """同一时刻只让一个进程换令牌

    换完服务端给的 refreshToken 是新的，两个进程拿着同一个各换各的，必有一个被拒。
    锁是 LOCK 上的文件锁，进程退出自动松开；等了 timeout 秒还没等到也照常往下走，
    图标不能卡在这儿。
    """
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                # 锁在别人手里就等一等再试；别的错误（或者等太久了）不等了，照常往下走
                if e.errno not in (errno.EWOULDBLOCK, errno.EACCES) or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)  # 关掉文件，锁就松了


def refresh(session, timeout=TIMEOUT):
    """用 refreshToken 换一对新的登录态，存盘，返回新的

    请求发到登录服务（MANAGEMENT），不是网关。等锁的工夫别的进程已经换过了，就直接用它
    换好的，不再找服务端要第二遍。
    抛 SessionExpired：手里没有 refreshToken、登录态到期了，或者服务端拒了（400/401/403）。
    连不上登录服务（不在公司网络里）抛的是普通的 GatewayError，菜单里只变灰，不提示重新
    登录：回到网络里下一次刷新就能换成功。
    """
    if not session.get("refreshToken"):
        raise SessionExpired("没有 refreshToken，重新导入一次")
    # refreshToken 到 accessToken 过期前半小时才生效（nbf），之后 30 天内有效（exp）。生效前
    # 拿去换服务端直接拒，那不算登录态失效，别去问它；已经过期了也不用问
    token = claims(session["refreshToken"]) or {}
    now = time.time()
    if isinstance(token.get("nbf"), (int, float)) and now < token["nbf"]:
        raise GatewayError("还没到换登录态的时间")
    if isinstance(token.get("exp"), (int, float)) and now > token["exp"]:
        raise SessionExpired("登录态到期了（登录后 30 天），重新导入一次")
    with exclusive():
        current = read_session()
        if current and current != session:
            return current
        try:
            data = post("/api/v3/user/refresh", session["refreshToken"], {}, timeout, MANAGEMENT)
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403):
                raise SessionExpired(f"续期被拒（HTTP {e.code}）") from None
            raise GatewayError(f"续期失败（HTTP {e.code}）") from None
        except OSError as e:
            raise unreachable(e, "登录服务") from None
        if not isinstance(data, dict):
            raise GatewayError("续期接口返回的内容认不出来")
        fresh = dict(session)
        for key in fresh:  # 服务端没给、或者给的不是字符串，就继续用原来的
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                fresh[key] = value.strip()
        write_session(fresh)
        return fresh


def today_used(token, timeout=TIMEOUT):
    """今天（北京时间的自然日）用掉的额度（美元），拿不到返回 None，账面余额照常给

    和控制台「用量」页是同一个接口（见文件开头），按天分桶，今天这一桶的 usedQuota 加起来
    就是它。控制台是分批汇总的：2026-12-01 实测每 10 分钟一批，16 点那一小时的数和「已用额度」
    同一次跳变一模一样，比余额实际扣款的时刻最多晚十来分钟。它按请求发生的时间归天，
    昨天深夜的用量不会算到今天。

    余额已经拿到了才来问它，所以令牌肯定是对的，这里不管 401：接口变了、超时、内容认不出来，
    都只是今天这个数不显示，不让余额和已用额度跟着变灰。
    """
    start, end = today_range()
    try:
        points = post("/api/v1/usage/timeseries", token,
                      {"filter": {"groups": [GROUP], "start": start, "end": end},
                       "bucket": "UsageBucketDay", "groupBy": "UsageDimensionUnset"}, timeout)["points"]
        # 每一桶先过检再加：int() 对浮点数是截断的，先加后检的话 1.5 会被当成 1，显示成 $0.00
        return round(sum(units(point["usedQuota"]) for point in points) / UNIT, 2)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def ask(token, timeout=TIMEOUT):
    """查一次额度，返回 {"remain", "used", "today_used", "updated"}（金额是美元），并记进 CACHE

    401 等于服务端不认这个 accessToken，原样抛出 HTTPError，由 quota() 去换新的再试。
    """
    try:
        data = post("/api/v1/usage/quota-summary", token, {"group": GROUP}, timeout)
        summary = data["summary"]
        result = {"remain": dollars(summary["remain"]), "used": dollars(summary["totalUsed"]),
                  "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    except urllib.error.HTTPError:
        raise
    except OSError as e:
        raise unreachable(e, "控制台") from None
    except (ValueError, KeyError, TypeError) as e:
        raise GatewayError(f"额度接口返回的内容认不出来（{type(e).__name__}）") from None
    result["today_used"] = today_used(token, timeout)
    try:
        _save(CACHE, result, 0o644)
    except OSError:
        pass  # 记不下来只影响断网时的兜底，数本身已经拿到了
    return result


def configured_session(timeout):
    """配好了、登录态也在的话返回它（{accessToken, refreshToken}）；accessToken 眼看要过期的，先换了再用

    地址没填或者填得不像网址、没有登录态，抛 NotConfigured；要换又换不了，抛的是 refresh() 里的那几种。
    平时不发请求，只在要换令牌时才去找登录服务。
    """
    for url in (BASE, MANAGEMENT):  # 地址没填或者填得不像网址，都当没配置，别拿着它去发请求
        if not url.startswith(("http://", "https://")):
            raise NotConfigured("还没在 .env 里填控制台和登录服务的地址（GATEWAY_URL、GATEWAY_MANAGEMENT_URL）")
    session = read_session()
    if not session:
        raise NotConfigured("还没有登录态")
    exp = expires_at(session["accessToken"])
    if exp is not None and exp - time.time() < EXPIRING:  # 眼看要过期，先换了再用，省得白吃一次 401
        session = refresh(session, timeout)
    return session


def ask_valid(fetch, timeout, what):
    """拿一个能用的 accessToken 让 fetch(token, timeout) 去查；服务端不认（401）就换新的登录态再查一次

    fetch 查到了就返回结果，接口回 4xx/5xx 时抛 HTTPError（状态码在 e.code）。这里只管两件事：不是 401
    的状态码换成 GatewayError；401 换了登录态还是 401，就是登录态失效（SessionExpired）。
    what 是接口的名字，写进错误消息里。
    """
    session = configured_session(timeout)
    try:
        return fetch(session["accessToken"], timeout)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise GatewayError(f"{what}接口返回 HTTP {e.code}") from None
    session = refresh(session, timeout)  # 服务端不认这个 accessToken，换新的再试一次
    try:
        return fetch(session["accessToken"], timeout)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SessionExpired("换了登录态服务端还是不认，重新导入一次") from None
        raise GatewayError(f"{what}接口返回 HTTP {e.code}") from None


def quota(timeout=TIMEOUT):
    """查一次额度，返回 ask() 的结果。拿不到就抛 GatewayError 或它的子类"""
    return ask_valid(ask, timeout, "额度")


def availability(token, timeout=TIMEOUT):
    """盯着的那几个模型近 5 分钟、近 60 分钟的可用性：{"models": {模型: {"m5", "m60"}}, "updated"}

    和控制台「模型实时指标」页是同一个接口（见文件开头），窗口是它的 windowMinutes。统计的是整个组里
    所有人的请求，不只是本人的；可用性是 0~1 的小数，没失败的调用占多少。窗口里没有请求的模型接口不
    返回（2026-12-23 实测），记成 None。一行认不出来就跳过这一行，那个模型当这个窗口没有请求；接口变了、
    有返回却一行都认不出来，才算整块没拿到（抛 ValueError）。连不上、超时、接口回错误状态码是 OSError，
    原样往外抛，由 fetch_stats() 处理。
    """
    names = watched()
    result = {name: {} for name in names}
    for minutes, key in ((5, "m5"), (60, "m60")):
        per_model = post("/api/v1/stats/requests", token,
                         {"windowMinutes": minutes, "models": list(names), "skipChannelStats": True,
                          "group": GROUP}, timeout)["perModel"]
        if not isinstance(per_model, list):
            raise TypeError("perModel 不是列表")
        read = [pair for pair in map(live_row, per_model) if pair]
        if per_model and not read:
            raise ValueError("一行都认不出来")
        by_name = dict(read)
        for name in names:
            result[name][key] = by_name.get(name.lower())
    return {"models": result, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}


def model_cost(token, timeout=TIMEOUT):
    """按模型的金额：{"days": {天数: {模型（小写）: cost_row()}}, "updated"}

    和控制台「用量指标」页「按模型」那张表是同一个接口（见文件开头），WINDOWS 里的几个天数各查一次。
    金额是网关按你的账号记的 usedQuota，别的设备上用的也在内；没走网关的模型（ZCode 里的 GLM 系列）
    不在返回里。一行认不出来就跳过这一行，那个模型不标金额；接口变了、有返回却一行都认不出来，才算
    整块没拿到（抛 ValueError），不然页面上是“没有金额”而不是“没拿到”，看不出接口变了。没有结算请求
    也没有金额的行也不算——那是网关上的同名列（2026-12-24 看到 glm-5.3-flash 在网关上只有失败的请求），
    本机那些用量并不经过网关。连不上、超时、接口回错误状态码是 OSError，原样往外抛，由 fetch_stats() 处理。
    """
    table = {}
    for count in WINDOWS:
        start, end = day_range(count)
        rows = post("/api/v1/stats/usage-rollup", token,
                    {"startTime": start, "endTime": end, "groups": [GROUP],
                     "openIds": [], "tokens": [], "models": [], "channels": [],  # 和控制台页面一样，这些都不筛
                     "dimension": "model", "orderBy": "usedQuota", "limit": 500, "seriesRows": 0}, timeout)["rows"]
        if not isinstance(rows, list):
            raise TypeError("rows 不是列表")
        found, readable = {}, 0
        for row in rows:
            row_cost = cost_row(row) if isinstance(row, dict) and isinstance(row.get("key"), str) else None
            if row_cost is None:
                continue
            readable += 1
            if row_cost["requests"] or row_cost["usd"]:
                found[row["key"].strip().lower()] = row_cost
        if rows and not readable:  # 有返回却一行都读不出来才是接口变了；读得出来但都是 0 的是真的没用
            raise ValueError("一行都认不出来")
        table[str(count)] = found
    return {"days": table, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}


def _read_part(path, key):
    """一个缓存文件里的 {key: 字典, "updated": "年-月-日 时:分:秒"}。文件读不出来、不是 JSON、缺字段、
    key 底下不是字典，都返回 None（当成从没拿到过）"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {key: data[key], "updated": data["updated"]} if isinstance(data[key], dict) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def read_cost():
    """上一次拿到的按模型金额 {"days", "updated"}（见 model_cost()），没有或者读不出来返回 None"""
    return _read_part(COST_CACHE, "days")


def read_live():
    """上一次拿到的可用性 {"models", "updated"}（见 availability()），没有或者读不出来返回 None"""
    return _read_part(LIVE_CACHE, "models")


def outdated():
    """金额和可用性哪一部分过了有效期：{"live"}、{"cost"}、两个都有，或者都没过期（空集）

    期限是 COST_TTL、LIVE_TTL，从缓存文件的修改时间算。菜单栏图标和图表服务两个进程都会查、都会写这两个
    文件，所以有效期按文件算，不记在进程里。
    """
    return {part for part, path, ttl in (("live", LIVE_CACHE, LIVE_TTL), ("cost", COST_CACHE, COST_TTL))
            if age_of(path) > ttl}


def cached_stats():
    """两个缓存文件里的数 {"cost", "live"}，每一部分带上 state：在有效期内是 ok，过了有效期是 stale（还是上一次的数）"""
    result = {"cost": read_cost(), "live": read_live()}
    stale = outdated()
    for part in ("cost", "live"):
        if result[part] is not None:
            result[part]["state"] = "stale" if part in stale else "ok"
    return result


def fetch_stats(timeout=TIMEOUT):
    """把过了有效期的那部分重新查一遍，记进它的缓存文件。都没过期就不发请求

    拿不到就抛 GatewayError 或它的子类，规则同 quota()。可用性先查：它是实时盯着的，控制台真慢起来、
    BUDGET 秒内查不完时先保它。查到了的部分当场记下，后面的没查到不牵连它；接口返回的内容认不出来的
    部分没记，还是过期的，由 stats() 看出来。
    """
    parts = outdated()
    if not parts:
        return

    def run(token, limit):
        deadline = time.monotonic() + BUDGET
        for part, path, fetch in (("live", LIVE_CACHE, availability), ("cost", COST_CACHE, model_cost)):
            if part not in parts:
                continue
            left = min(limit, deadline - time.monotonic())  # 这一个请求最多还能等多久
            if left <= 0:
                raise GatewayError("控制台太慢，没查完")
            try:
                fresh = fetch(token, left)
            except urllib.error.HTTPError:
                raise  # 接口回的错误状态码，交给 ask_valid()：401 去换登录态，别的换成 GatewayError
            except OSError as e:  # 到这儿的是连不上、超时（HTTPError 也是 OSError，上面先接走了）
                raise unreachable(e, "控制台") from None
            except (ValueError, KeyError, TypeError, AttributeError):
                fresh = None  # 接口变了、内容认不出来：这一部分留着上一次的数
            if fresh is not None:
                try:
                    _save(path, fresh, 0o644)
                except OSError:
                    pass  # 记不下来只影响断网时的兜底

    ask_valid(run, timeout, "用量统计")


def stats(timeout=TIMEOUT):
    """菜单栏每次刷新调这个，不抛异常：{"state", "cost", "live", "reason"}

    cost、live 见 model_cost()、availability()，各带一个 state（见 cached_stats()）。外层的 state 是两部分的
    汇总：都在有效期内才是 ok，否则是 stale，reason 说明哪部分为什么没拿到新的。expired 和 unconfigured
    只有 state 和 reason。
    """
    reason = ""
    try:
        fetch_stats(timeout)
    except GatewayError as e:
        if e.state in ("expired", "unconfigured"):
            return {"state": e.state, "cost": None, "live": None, "reason": str(e)}
        reason = str(e)
    result = cached_stats()
    stale = outdated()  # 查过了还过期：要么上面抛了错，要么接口返回的内容认不出来、没记下来
    return {"state": "stale" if stale else "ok", **result,
            "reason": reason or ("用量统计接口返回的内容认不出来" if stale else "")}


def current():
    """菜单栏每次刷新调这个，不抛异常：{"state", "remain", "used", "today_used", "updated", "reason"}

    state 是 ok 时中间几项是刚拿到的数；stale 时是上一次的数（从没拿到过就没有这几项），
    reason 说明这次为什么没拿到；expired 和 unconfigured 只有 state 和 reason。
    today_used 是今天用掉的额度，这次没拿到时是 None（见 today_used()）。
    """
    cached = read_cache()
    try:
        return {"state": "ok", **quota()}
    except GatewayError as e:
        return {"state": e.state, **(cached if e.state == "stale" else {}), "reason": str(e)}


def login():
    """把剪贴板里的登录态存进 SESSION，存好清空剪贴板

    剪贴板里应该是控制台 Console 里那行 copy(...) 放进去的 JSON，见文件开头。
    """
    raw = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=10).stdout.strip()
    try:
        data = json.loads(raw)
        session = {key: data[key].strip() for key in ("accessToken", "refreshToken")}
        if not all(session.values()):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        sys.exit("剪贴板里不是登录态。先在控制台那一页的 Console 里执行 README「GLM 网关额度」里 copy(...) 那一行")
    write_session(session)
    # 登录态在管理接口那里代表本人的全部权限，别留在剪贴板里等着被误粘贴出去
    subprocess.run(["pbcopy"], input="", text=True, check=False)
    print(f"登录态已存到 {SESSION.parent.name}/{SESSION.name}（只有本人可读），剪贴板已清空。"
          "运行 .venv/bin/python gateway.py 看一眼数对不对")


def avail_text(value):
    """可用性 -> "88.9%"，这个窗口里没有请求（None）是 "—"。都是 6 个字符宽，上下几行列在一起才对得齐"""
    return "     —" if value is None else f"{value * 100:5.1f}%"


def moment(stamp):
    """接口给的“年-月-日 时:分:秒”：今天的只留时分，不是今天的带上月日"""
    date, clock = stamp.split()
    return clock[:5] if date == time.strftime("%Y-%m-%d") else f"{date[5:]} {clock[:5]}"


def stats_lines(stats):
    """直接运行本脚本时，额度后面再打的几行：盯着的模型的可用性，各模型今天、近 7 天、近 30 天的金额

    输入是 stats() 的结果。哪部分是上一次的数、或者没拿到，抬头里写明。
    """
    lines = []
    live, cost, reason = stats.get("live"), stats.get("cost"), stats.get("reason", "")
    if live:
        lines.append(f"模型可用性 · 没拿到新的（{reason}），下面是 {moment(live['updated'])} 的数"
                     if live["state"] == "stale" else
                     f"模型可用性 · 近 5 分钟 / 近 60 分钟 · 更新于 {moment(live['updated'])}")
        for name, value in live["models"].items():
            lines.append(f"  {name:<24}{avail_text(value.get('m5'))} {avail_text(value.get('m60'))}")
    elif stats.get("state") == "stale":
        lines.append(f"模型可用性  拿不到（{reason}）")
    if cost:
        table = cost["days"]
        lines.append(f"按模型金额 · 近 7 天最多的 8 个 · 没拿到新的（{reason}），下面是 {moment(cost['updated'])} 的数"
                     if cost["state"] == "stale" else
                     f"按模型金额（美元）· 近 7 天最多的 8 个 · 更新于 {moment(cost['updated'])}")
        lines.append(f"  {'模型':<22}{'今天':>8}{'近 7 天':>8}{'近 30 天':>8}")
        week = table.get("7", {})
        names = set().union(*table.values()) if table else set()
        for name in sorted(names, key=lambda n: -week.get(n, {}).get("usd", 0))[:8]:
            cells = [table.get(window, {}).get(name) for window in ("1", "7", "30")]
            lines.append(f"  {name:<22}" + "".join("         —" if c is None else f"{money(c['usd']):>10}"
                                                   for c in cells))
    return lines


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if "--login" in sys.argv[1:]:
        login()
        return
    result = current()
    if "remain" not in result:
        print(result["reason"])
        sys.exit(1)
    lines = [f"账面余额  {money(result['remain'])}", f"已用额度  {money(result['used'])}",
             f"今日已用  {money(result['today_used']) if result.get('today_used') is not None else '拿不到'}"]
    if result["state"] != "ok":
        lines.insert(0, f"{result['reason']}，下面是 {result['updated']} 拿到的数")
    try:  # 可用性和金额只是顺带打的，出什么岔子都不影响额度和退出码
        extra = stats_lines(stats())
    except Exception as e:  # noqa: BLE001
        extra = [f"模型可用性和金额读取失败（{type(e).__name__}）"]
    print("\n".join([*lines, f"更新于    {result['updated']}", *extra]))
    if result["state"] != "ok":
        sys.exit(1)


if __name__ == "__main__":
    main()
