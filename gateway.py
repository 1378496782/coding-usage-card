#!/usr/bin/env python3
"""GLM 网关控制台上的额度：账面余额、已用额度，以及今天用掉了多少

菜单栏图标和图表页的「今日」用。数和控制台首页（地址栏是 <控制台>/<组名>/dashboard）是
同一个接口出来的：
  POST <控制台>/api/v1/usage/quota-summary
                                summary.remain 是账面余额，summary.totalUsed 是已用额度
  POST <控制台>/api/v1/usage/timeseries
                                按北京时间的自然日分桶，今天这一桶的 usedQuota 就是今日已用，
                                和控制台「用量」页是同一个数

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
LOCK = HERE / ".cache" / "gateway-session.lock"  # 换令牌时的锁，见 exclusive()
TIMEOUT = 3  # 秒，一次请求最多等这么久
UNIT = 1e9  # 接口里的金额以十亿分之一美元计数
LOW_BALANCE = 50  # 账面余额（美元）低于它，菜单栏图标标红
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


def today_range(now=None):
    """今天这个自然日的 [起, 止)，按北京时间，写成接口要的 ISO 时间。止是明天 0 点，不含在内

    控制台前端也是这么算的：start 是今天 0 点，end 是明天 0 点（2026-12-01 读它的
    utils 包）。给了 now（Unix 时间戳）就是那一刻所在的这一天，测试用。
    """
    now = datetime.datetime.fromtimestamp(time.time() if now is None else now, BEIJING)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.isoformat(), (start + datetime.timedelta(days=1)).isoformat()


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


def quota(timeout=TIMEOUT):
    """查一次额度，返回 ask() 的结果。拿不到就抛 GatewayError 或它的子类"""
    for url in (BASE, MANAGEMENT):  # 地址没填或者填得不像网址，都当没配置，别拿着它去发请求
        if not url.startswith(("http://", "https://")):
            raise NotConfigured("还没在 .env 里填控制台和登录服务的地址（GATEWAY_URL、GATEWAY_MANAGEMENT_URL）")
    session = read_session()
    if not session:
        raise NotConfigured("还没有登录态")
    exp = expires_at(session["accessToken"])
    if exp is not None and exp - time.time() < EXPIRING:  # 眼看要过期，先换了再用，省得白吃一次 401
        session = refresh(session, timeout)
    try:
        return ask(session["accessToken"], timeout)
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise GatewayError(f"额度接口返回 HTTP {e.code}") from None
    session = refresh(session, timeout)  # 服务端不认这个 accessToken，换新的再试一次
    try:
        return ask(session["accessToken"], timeout)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise SessionExpired("换了登录态服务端还是不认，重新导入一次") from None
        raise GatewayError(f"额度接口返回 HTTP {e.code}") from None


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


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if "--login" in sys.argv[1:]:
        login()
        return
    result = current()
    if "remain" in result:
        lines = [f"账面余额  {money(result['remain'])}", f"已用额度  {money(result['used'])}",
                 f"今日已用  {money(result['today_used']) if result.get('today_used') is not None else '拿不到'}"]
        if result["state"] == "ok":
            print("\n".join(lines + [f"更新于    {result['updated']}"]))
            return
        print(f"{result['reason']}，下面是 {result['updated']} 拿到的数\n" + "\n".join(lines))
    else:
        print(result["reason"])
    sys.exit(1)


if __name__ == "__main__":
    main()
